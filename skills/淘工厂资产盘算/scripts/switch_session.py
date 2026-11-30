"""Server-verified checkpoints for serial account changes."""
from contextlib import contextmanager


@contextmanager
def probe(browser, transport, *, signed_out):
    """Yield a verified state and keep the authenticated snapshot scoped to work."""
    from pansuan_pipeline import DEPENDENCIES
    from company_run import load_module
    import sys

    login_script = DEPENDENCIES[0][1]
    scripts = str(login_script.parent)
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    from playwright_session import MCPError, SessionScope, read_tmall_logout_snapshot, scoped_opener

    login = load_module(login_script.with_name('tmall_session.py'), 'serial_tmall_session')
    with SessionScope() as scope:
        if scope.borrowed:
            yield False
            return
        try:
            if signed_out:
                snapshot = read_tmall_logout_snapshot(browser)
                headers = {'user-agent': snapshot['userAgent']}
                session = scoped_opener(snapshot['cookies'])
            else:
                built = login.build_session(transport, browser)
                headers, session = built['headers'], built['session']
            verified = login.login_status(headers, session) is (not signed_out)
        except (OSError, ValueError, MCPError, login.SessionError):
            verified = False
        yield verified
