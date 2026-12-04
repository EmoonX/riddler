from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
import posixpath
import re
from urllib.parse import urljoin, urlsplit
import warnings

from bs4 import BeautifulSoup, MarkupResemblesLocatorWarning
import httpx2
from quart import Blueprint, current_app, render_template, request
from quartcord import requires_authorization

from admin.admin_auth import admin_auth
from admin.archive import PageSnapshot
from credentials import get_path_credentials
from inject import get_riddle
from levels import absolute_paths, get_pages, listify
from process import is_trivial_redirect, process_url
from util.db import database

admin_health = Blueprint('admin_health', __name__)

status_symbols = {
    200: '✔️',
    301: '🧭',
    302: '🧭',
    401: '⛔',
    403: '🔴',
    404: '🔴',
    412: '❓',
}

warnings.filterwarnings("ignore", category=MarkupResemblesLocatorWarning)


@admin_health.get('/admin/<alias>/health-diagnostics')
@requires_authorization
async def health_diagnostics(alias: str, background: bool = False):
    '''Run level/page health diagnostics for a given riddle.'''

    await admin_auth(alias)

    args = request.args
    if bool(args.get('background')) and not background:
        # Run background diagnostics to avoid worker timeout restarts
        current_app.add_background_task(
            health_diagnostics, alias, background=True
        )
        return f"[{alias}] Running Health Diagnostics in the background...", 202
    
    riddle = await get_riddle(alias)
    all_pages_by_level = await get_pages(
        alias,
        include_hidden=True,
        include_unlisted=True,
        include_removed=args.get('includeRemoved'),
        index_by_levels=True,
        as_json=False,
        admin=True,
    )
    redo_existing = bool(args.get('redoExisting'))
    show_new_in_days = int(args.get('showNewInDays', 0))
    start_level = args.get('start')
    end_level = args.get('end')

    async def _retrieve_page(
        path: str, page_data: dict, include_level: bool,
    ) -> dict:
        '''
        Retrieve page directly from riddle's host through web request,
        unless `include_level` or `redo_existing` conditions are(n't) met.
        '''
        
        url = await _build_url(path)
        page_data |= {'url': url}

        if show_new_in_days:
            # Mark page as *new* if existing and newer than the X days given
            if snapshot := await PageSnapshot.get_latest(alias, path):
                page_data |= {
                    'content_hash': snapshot.content_hash,
                    'retrieval_time': snapshot.retrieval_time,
                }
                tdiff = datetime.utcnow() - snapshot.retrieval_time
                if tdiff.days < show_new_in_days:
                    page_data['new'] = True

        if not include_level:
            return page_data
        if not redo_existing and page_data['status_code'] in [None, 405]:
            if await PageSnapshot.get_latest(alias, path):
                # Path has already been recorded, so skip it as instructed
                page_data |= {
                    'status_symbol': status_symbols.get(page_data['status_code'])
                }
                return page_data

        headers = {
            # Impersonate real browser so certain hosts don't throw 412
            'User-Agent': (
                'Mozilla/5.0 (Windows NT 11.0; Win64; x64; rv:128.0) '
                'Gecko/20100101 Firefox/128.0'
            )
        }
        cookies = {}
        _path = path
        method = 'GET'
        res = redirect_path = None
        while res is None:
            res = httpx2.request(
                method,
                _build_request_url(url),
                headers=headers,
                cookies=cookies,
                follow_redirects=False,  # don't follow 30x redirects
                timeout=10,
            )
            html_exts = ['', '.htm', '.html', '.php']
            if res.status_code < 400 and Path(_path).suffix in html_exts:
                # Look out for redirects (30x and <meta> ones)
                redirect_path = \
                    await _find_and_parse_redirect(_path, res, raw=True)
                if redirect_path and is_trivial_redirect(_path, redirect_path):
                    # Disregard trivial redirects; retrieve next URL in chain
                    if redirect_path == _path:
                        raise httpx2.TooManyRedirects(url)
                    url = await _build_url(redirect_path)
                    _path = redirect_path
                    res = redirect_path = None
            elif res.status_code == 405:
                # POST-only webpage/endpoint most likely
                method = 'POST'
                res = None

        status_code = res.status_code if method == 'GET' else 405
        page_data |= {
            'status_code': status_code,
            'status_symbol': status_symbols.get(status_code),
        }
        await _update_status_code(path, status_code)
        if status_code < 400 or status_code == 405:
            if redirect_path:
                # Get (possibly) non raw redirect path
                redirect_path = await _find_and_parse_redirect(path, res)
                await _record_redirect(path, redirect_path)
                page_data['redirects_to'] = redirect_path

            # Valid page, so archive it if new/changed
            if last_modified := res.headers.get('Last-Modified'):
                last_modified = parsedate_to_datetime(last_modified)
            snapshot = PageSnapshot(
                alias,
                path,
                retrieval_time=datetime.utcnow(),
                last_modified=last_modified,
                content=res.content,
            )
            if await snapshot.record_hash():
                snapshot.save()
                page_data['new'] = True
            page_data['content_hash'] = snapshot.content_hash
            page_data['retrieval_time'] = snapshot.retrieval_time

        return page_data

    async def _build_url(path: str) -> str:
        '''Build full external URL, embedding credentials if needed.'''

        url = f"{riddle['root_path']}{path}"

        if riddle['root_path'].endswith('.wixsite.com'):
            # wixsite.com's sibling static hosts
            if path.startswith('/media'):
                url = f"https://static.wixstatic.com{path}"
            elif path.startswith('/mp3'):
                url = f"https://music.wixstatic.com{path}"

        credentials = await get_path_credentials(alias, path)
        username = credentials['username'] or ''
        password = credentials['password'] or ''
        if riddle['alias'] == 'notpron' and path.startswith('/jerk2'):
            username = '???'
            password = '???'
        if username and password:
            if alias == 'string':
                if '?' in url:
                    url += f"&username={username}&password={password}"
                else:
                    url += f"?username={username}&password={password}"
            else:
                url = url.replace('://', f"://{username}:{password}@")

        return url
 
    def _build_request_url(url: str) -> str:
        '''Build request-safe URL, accounting for quirks of certain hosts.'''

        parsed_url = urlsplit(url)
        if parsed_url.netloc.endswith('.neocities.org'):
            # Mask `.` as hex code to trick neocities's `.htm[l]` stripping
            url_no_ext, _, ext = url.rpartition('.')
            if ext in ['htm', 'html']:
                url = url_no_ext + '%2E' + ext

        if url.endswith('?'):
            # Append dummy key/value so `httpx2` doesn't ignore the '?'
            url += '_='
        
        return url

    async def _find_and_parse_redirect(
        path: str, response: httpx2.Response, raw: bool = False,
    ) -> str | None:
        '''
        Search for and parse redirect path when page either:
            - comes from a `30x` response (`Location` header); or
            - contains `<script> [window.]location[.href] = '...'; </script>`; or
            - contains `<meta http-equiv="refresh" content="...">`.
        '''

        def _extract_redirect_href(res: httpx2.Response) -> str | None:
            '''Extract redirect href from response (header/content), if any.'''

            if location := res.headers.get('Location'):
                # 30x response, direct `Location` header
                return location
            
            # Parse HTML content in search of specific tags and patterns
            soup = BeautifulSoup(res.text, features='html.parser')

            # <script> window.location.href = '...'; </script>
            if soup.script:
                location_regex = \
                    r'''(window[.])?location([.]href)?\s*=\s*['"](.+)['"][;]?'''
                if match := re.fullmatch(
                    location_regex,
                    soup.script.text.strip()
                ):
                    return match[3]
                if match := re.fullmatch(
                    # Manage timed JS redirects (e.g. kermit)
                    rf'''setTimeout[(]['"]{location_regex}['"],\s*\d+[)][;]?''',
                    soup.script.text.strip()
                ):
                    return match[3]

            # Ad hoc for dracula redirects
            if soup.body and 'onload' in soup.body.attrs:
                if match := re.search(
                    r'''^MM_goToURL[(]'parent','(.+)'[)]''',
                    soup.body.attrs['onload']
                ):
                    return match[1]

            # <meta http-equiv="refresh" content="X; URL='...'">
            meta_refresh_tag = soup.find(
                'meta', {'http-equiv': re.compile('refresh', re.I)}
            )
            if meta_refresh_tag:
                content = meta_refresh_tag.attrs['content'].strip()
                pattern = re.compile(
                    r"""(\d*[.]?\d*)\s*[;]?\s*(URL\s*=\s*)?['"]?(.+?)['"]?""",
                    re.I
                )
                if match := pattern.fullmatch(content):
                    return match[3]

            return None

        href = _extract_redirect_href(response)
        if not href:
            return None

        # Build processed path from href
        # (either an actual riddle page or full external link)
        redirect_url = urljoin(f"{riddle['root_path']}{path}", href)
        redirect_alias, redirect_path = await process_url(
            None, redirect_url, admin=True, status_code=(None if raw else 200)
        )

        if redirect_alias != alias:
            return redirect_url
        return redirect_path

    async def _record_redirect(path_from: str, path_to: str | None):
        '''Record redirect in database.'''
        query = '''
            UPDATE level_pages
            SET redirects_to = :redirect_path
            WHERE riddle = :riddle AND path = :path
        '''
        values = {'riddle': alias, 'path': path_from, 'redirect_path': path_to}
        if await database.execute(query, values):
            print(
                f"> \033[1m[{alias}]\033[0m "
                f"Added redirect \033[3m{path_from} ➜ \033[1m{path_to}\033[0m",
                flush=True
            )

    async def _update_status_code(path: str, status_code: int):
        '''Mark response status code of page's last request (NULL if 200/OK).'''
        query = '''
            UPDATE level_pages
            SET status_code = :status_code
            WHERE riddle = :riddle AND path = :path
        '''
        values = {
            'riddle': alias,
            'path': path,
            'status_code': status_code if status_code != 200 else None,
        }
        await database.execute(query, values)

    # Start iterating at user-informed level (if any)
    levels = {}
    all_pages_by_path = {}
    include_level = not bool(start_level)
    for name, level in all_pages_by_level.items():
        include_level |= name == start_level
        if include_level:
            if name != 'Unlisted':
                print(
                    f"> \033[1m[{alias}]\033[0m Fetching page data for {name}…",
                    flush=True
                )
            else:
                print(
                    f"> \033[1m[{alias}]\033[0m Fetching unlisted page data…",
                    flush=True
                )

        pages = {}
        for path, page_data in absolute_paths(level['/']):
            page_data = await _retrieve_page(path, page_data, include_level)
            pages[path] = all_pages_by_path[path] = page_data

        # Show front page/image paths at the top
        level |= {'pages': {}}
        level['frontPages'] = listify(level.get('frontPage'))
        for path in level['frontPages']:
            if front_page := pages.get(path):
                level['pages'] |= {path: front_page | {'flag': 'front-page'}}
                del pages[path]
        if level['frontPages']:
            image_path = posixpath.join(
                # Use `posixpath` to avoid `urljoin`'s '..' resolution
                f"{level['frontPages'][0].rpartition('/')[0]}/",
                level.get('image') or '',
            )
            if image_page := pages.get(image_path):
                level['pages'] |= {
                    image_path: image_page | {'flag': 'front-image'}
                }
                del pages[image_path]

        # Show remaining paths, with answer(s) at the bottom
        level['answers'] = listify(level.get('answer'))
        answer_pages = []
        for path in level['answers']:
            if page := pages.pop(path, None):
                answer_pages.append(page)
        level['pages'] |= pages            
        level['pages'] |= {
            page['path']: page | {'flag': 'answer'}
            for page in answer_pages
        }

        if include_level:
            # Include levels only within the [start, end] range (when given)
            levels[name] = level

            if args.get('orderBy') == 'time':
                # Order displayed pages by harvest time
                level['pages'] = dict(sorted(
                    level['pages'].items(),
                    key=lambda page: page[1].get('time') or datetime.min,
                ))

        include_level &= not name == end_level

    # TODO
    # Retroactively grant user records for non-demo riddles; temp-fix for now
    query = '''
        UPDATE user_pages up
        SET level_name = (
            SELECT level_name FROM level_pages lp
            WHERE up.riddle = lp.riddle AND up.path = lp.path
        )
        WHERE level_name IS NULL AND up.riddle IN (
            SELECT alias FROM riddles
            WHERE demo IS NOT TRUE
        )
    '''
    await database.execute(query)

    return await render_template(
        'admin/health.htm',
        riddle=riddle, levels=levels, all_pages_by_path=all_pages_by_path,
    )
