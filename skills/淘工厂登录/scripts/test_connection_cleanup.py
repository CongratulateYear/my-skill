"""Synthetic only: no browser, credentials or network."""
import json
import subprocess
import unittest
from unittest.mock import Mock, patch
import playwright_session as p

class CleanupTests(unittest.TestCase):
    def test_cleanup_after_success_and_failure(self):
        for result in ({'cookies': [], 'userAgent': 'Chrome/999'}, {'bad': True}):
            client = Mock()
            client.run_code.return_value = result
            with patch.object(p.sys, 'platform', 'darwin'):
                if 'bad' in result:
                    with self.assertRaises(p.MCPError):
                        p._acquire_direct(['https://tgc.tmall.com/'], client=client)
                else:
                    self.assertIs(p._acquire_direct(['https://tgc.tmall.com/'], client=client), result)
            client.close_connection_page.assert_called_once()

    def test_no_secret_error_and_disconnect_tolerated(self):
        client = object.__new__(p.MCPClient)
        client._client_name = 'memory-session-offline'
        client.run_code = Mock(side_effect=RuntimeError('sensitive'))
        self.assertFalse(client.close_connection_page())

    def test_only_matching_owned_page_closed_across_isolated_calls(self):
        client = object.__new__(p.MCPClient)
        client._client_name = 'memory-session-offline'
        scripts = []
        client.run_code = lambda code: scripts.append(code) or {'closed': 1, 'matched': 1}
        self.assertTrue(client.close_connection_page())
        acquisition = Mock(_client_name=client._client_name)
        acquisition.run_code.return_value = {'cookies': [], 'userAgent': 'Chrome/999'}
        with patch.object(p.sys, 'platform', 'darwin'):
            p._acquire_direct(['https://tgc.tmall.com/'], client=acquisition)
        track = acquisition.run_code.call_args.args[0]
        script = r'''const vm = require('node:vm');
const {EventEmitter} = require('node:events');
const [track, close] = JSON.parse(process.argv[1]);
const run = (source, page) => vm.runInNewContext('(' + source + ')(page)', {page, URL});
const base = 'chrome-extension://mmlmfjhmonkocbjadbfplnigmagldckm/connect.html';
function url(name, relay='ws://[::1]:1234/extension/offline-123', protocol='2') {
 const u=new URL(base); u.searchParams.set('client',JSON.stringify({name}));
 u.searchParams.set('mcpRelayUrl',relay);u.searchParams.set('protocolVersion',protocol);return u.href;
}
class Page extends EventEmitter {
 constructor(value) { super(); this.value = value; this.closed = 0; this.frame = {url:()=>this.value}; }
 url() { return this.value; }
 mainFrame() { return this.frame; }
 navigate(url) {this.value = url; this.emit('framenavigated', this.frame); }
 async close() {this.closed++;}
}
const own = () => new Page(url('memory-session-offline'));
const unrelated = () => [new Page('about:blank'), new Page('https://tgc.tmall.com/'),
 new Page(url('memory-session-other')),
 new Page(url('memory-session-offline','ws://evil.invalid/extension/abc')),
 new Page(url('memory-session-offline','ws://127.0.0.1:9999/extension/owned','1'))];
async function check(before, after, expected, matched) {
 let pages = before;
 const context = {pages:()=>pages, cookies:async()=>[]};
 const active = {context:()=>context, evaluate:async()=>'Chrome/999'};
 await run(track, active);
 pages = after();
 const result = await run(close, active);
 if (result.closed !== (expected ? 1 : 0) || result.matched !== matched ||
     pages.some(p => p.closed !== (p === expected ? 1 : 0)) || before.some(p => p.listenerCount('framenavigated')))
   throw Error('ownership boundary failed');
}
(async()=>{
 const other = unrelated();
 let tab = own();
 await check([tab,...other],()=>[tab,...other],tab,1);
 tab = own();
 await check([tab,...other],()=>{tab.navigate('about:blank');return [...other,tab];},tab,1);
 tab = own();
 await check([tab,...other],()=>{tab.navigate('https://example.invalid');tab.navigate('about:blank');return [tab,...other];},null,0);
 tab = own();
 await check([tab,...other],()=>[...other,new Page('about:blank')],null,0);
 await check(other,()=>other,null,0);
 const duplicates = [own(),own()];
 await check(duplicates,()=>duplicates,null,2);
 // Acquisition and cleanup are separate run_code VM instances with no shared globals.
 const pages=[own(),...unrelated()];
 const context={pages:()=>pages,cookies:async()=>[]};
 const active={context:()=>context,evaluate:async()=>'Chrome/999'};
 await run(JSON.parse(process.argv[1])[0],active);
 pages[0].navigate('about:blank');
 const result=await run(close,active);
 if(result.closed!==1||pages[0].closed!==1) throw Error('isolated-context retention failed');
})().catch(e=>{console.error(e);process.exit(1)});'''
        result = subprocess.run(['node', '-e', script, json.dumps([track, scripts[0]])],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_token_auto_connect_initial_about_blank_closed_safely(self):
        client = object.__new__(p.MCPClient)
        client._client_name = 'memory-session-offline'
        client._token_configured = True
        close_scripts = []
        client.run_code = lambda code: close_scripts.append(code) or {'closed': 1, 'matched': 1}
        self.assertTrue(client.close_connection_page())

        acq_token = Mock(_client_name=client._client_name, _token_configured=True)
        acq_token.run_code.return_value = {'cookies': [], 'userAgent': 'Chrome/999'}
        acq_no_token = Mock(_client_name=client._client_name, _token_configured=False)
        acq_no_token.run_code.return_value = {'cookies': [], 'userAgent': 'Chrome/999'}
        with patch.object(p.sys, 'platform', 'darwin'):
            p._acquire_direct(['https://tgc.tmall.com/'], client=acq_token)
            p._acquire_direct(['https://tgc.tmall.com/'], client=acq_no_token)
        track_token = acq_token.run_code.call_args.args[0]
        track_no_token = acq_no_token.run_code.call_args.args[0]

        script = r'''const vm = require('node:vm');
const {EventEmitter} = require('node:events');
const [trackToken, trackNoToken, close] = JSON.parse(process.argv[1]);
const run = (source, page) => vm.runInNewContext('(' + source + ')(page)', {page, URL});
class Page extends EventEmitter {
 constructor(value) { super(); this.value = value; this.closed = 0; this.frame = {url:()=>this.value}; }
 url() { return this.value; }
 mainFrame() { return this.frame; }
 navigate(url) { this.value = url; this.emit('framenavigated', this.frame); }
 async close() { this.closed++; }
}
async function check(trackSource, before, after, expected, matched, activeIndex=0) {
 let pages = before;
 const context = {pages:()=>pages, cookies:async()=>[]};
 before.forEach(pg => { pg.context = () => context; pg.evaluate = async () => 'Chrome/999'; });
 const active = before[activeIndex];
 await run(trackSource, active);
 pages = after();
 const result = await run(close, active);
 if (result.closed !== (expected ? 1 : 0) || result.matched !== matched ||
     pages.some(pg => pg.closed !== (pg === expected ? 1 : 0)) || before.some(pg => pg.listenerCount('framenavigated')))
   throw Error('token blank boundary failed: ' + JSON.stringify({result, matched}));
}
(async()=>{
 // Token auto-connect: sole unnavigated about:blank tab is closed.
 const blank = new Page('about:blank');
 await check(trackToken, [blank], () => [blank], blank, 1);
 // Without token: lone about:blank must remain untouched.
 const untouched = new Page('about:blank');
 await check(trackNoToken, [untouched], () => [untouched], null, 0);
 // Token auto-connect guards: navigated away then back, replaced Page, extra tab, or non-blank tab.
 const nav = new Page('about:blank');
 await check(trackToken, [nav], () => { nav.navigate('https://tgc.tmall.com/'); nav.navigate('about:blank'); return [nav]; }, null, 0);
 const orig = new Page('about:blank');
 await check(trackToken, [orig], () => [new Page('about:blank')], null, 0);
 const shared = new Page('about:blank');
 await check(trackToken, [shared], () => [shared, new Page('https://tgc.tmall.com/')], null, 0);
 const twoBefore = [new Page('about:blank'), new Page('https://tgc.tmall.com/')];
 await check(trackToken, twoBefore, () => twoBefore, null, 0);
 const real = new Page('https://tgc.tmall.com/');
 await check(trackToken, [real], () => [real], null, 0);
})().catch(e=>{console.error(e);process.exit(1)});'''
        result = subprocess.run(['node', '-e', script, json.dumps([track_token, track_no_token, close_scripts[0]])],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

if __name__ == '__main__': unittest.main()
