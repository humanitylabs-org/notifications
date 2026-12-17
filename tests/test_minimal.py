import ast, json, subprocess, unittest
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
def constants(path):
    result = {}
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.Assign):
            try: result[node.targets[0].id] = ast.literal_eval(node.value)
            except (ValueError, TypeError, AttributeError): pass
    return result
class MinimalInboxTests(unittest.TestCase):
    def test_skin_gate(self):
        ns = {}; exec((ROOT/'mcp/minimal_assets.py').read_text(), ns)
        gate = ns['MINIMAL_ASSETS']['layout.js'][1]
        for skin in ['obsidian','obsidian-light','landscapes','landscapes-light','nebula','grove','tide','ember','signal']:
            for minimal in [False, True]:
                url = 'https://wizard.example/notifications/' + ('?layout=minimal' if minimal else '')
                code = 'const vm=require("node:vm");let result=null;const location={href:'+json.dumps(url)+',replace:u=>result=u};const window={WizardApp:{theme:{onChange:fn=>fn({skin:'+json.dumps(skin)+'})}}};vm.runInNewContext('+json.dumps(gate)+',{window,location,URL,document:{documentElement:{dataset:{}}}});console.log(JSON.stringify(result));'
                result = json.loads(subprocess.check_output(['node','-e',code]))
                wanted = skin in ['obsidian','obsidian-light','landscapes','landscapes-light']
                self.assertEqual(result is not None, wanted != minimal)
                if result is not None: self.assertEqual('layout=minimal' in result, wanted)
    def test_original_screen_preserved(self):
        import hashlib
        const = constants(ROOT/'mcp/tools.py')
        baseline = json.loads((ROOT/'tests/original-screen-hashes.json').read_text())
        self.assertEqual({k:hashlib.sha256(const[k].encode()).hexdigest() for k in baseline},baseline)
    def test_chat_is_supported_unsent_not_url_or_send(self):
        source = (ROOT/'web/minimal/inbox.js').read_text()
        self.assertIn('WizardApp.nav.openContextDraft', source)
        self.assertNotIn('nav.openThread', source)
        self.assertNotIn('?session=', source)
        self.assertIn("receipt.sent !== false", source)
        self.assertNotIn('confirm(', source)
        self.assertIn('Confirm mark all read', source)
    def test_swipe_strip_uses_chats_numbers_and_skin_gate(self):
        source = (ROOT/'web/minimal/inbox.js').read_text()
        for needle in ['LOCK = 10', 'RATIO = 1.3', 'GO = 70', 'VGO = 0.45', 'MS = 240', "EASE = 'cubic-bezier(.2,.8,.2,1)'", 'EDGE = 24',
                       "new Set(['obsidian', 'obsidian-light', 'landscapes', 'landscapes-light'])", 'innerWidth < 768']:
            self.assertIn(needle, source)
        self.assertNotIn('setTimeout(', source.split('const strip')[1].split('window.__ntStrip')[0])
    def test_served_minimal_assets_equal_the_sources(self):
        # Issue 42: a box serves the minimal view from mcp/minimal_assets.py; it must be main's web/minimal bytes
        # (run python3 mcp/embed_minimal.py after editing web/minimal).
        ns = {}; exec((ROOT/'mcp/minimal_assets.py').read_text(), ns)
        web = ROOT/'web/minimal'
        for served, source in [('minimal.css', 'styles.css'), ('minimal-kit.css', 'wizard-ui.css'), ('minimal.js', 'inbox.js'),
                               ('minimal-render.js', 'render.js'), ('minimal-boot.js', 'boot.js')]:
            self.assertEqual(ns['MINIMAL_ASSETS'][served][1], (web/source).read_text(), served + ' is stale: run mcp/embed_minimal.py')
    def test_floating_panels_have_their_own_solid_colour(self):
        # Issue 42: the page may be transparent when hosted; the options menu and picture viewer never are.
        css = (ROOT/'web/minimal/styles.css').read_text()
        self.assertIn('--nt-panel: var(--wz-panel, var(--wz-base, var(--canvas)));', css)
        for sel in ('.nt-options {', '#viewer {'):
            rule = css.split('\n' + sel, 1)[1].split('}', 1)[0]
            self.assertIn('background: var(--nt-panel);', rule, sel)
    def test_mark_unread_never_wraps(self):
        css = (ROOT/'web/minimal/styles.css').read_text()
        self.assertIn('.act span { max-width: 100%; white-space: nowrap;', css)
    def test_front_runs_from_source_with_a_small_start_command(self):
        # Linux refuses any single exec argument over 128 KiB ("argument list too long"); the front used to be one.
        text = (ROOT/'runtipi/docker-compose.yml').read_text()
        self.assertNotIn('BEGIN MCP FRONT', text)
        self.assertLess(len(text.encode()), 20 * 1024)
        front = text.split('\n  notifications:\n', 1)[1].split('\n  notifications-engine:\n', 1)[0]
        self.assertIn('    command:\n    - python\n    - /app/mcp/run.py\n', front)
        self.assertIn('    - ${APP_SOURCE_DIR}:/app:ro\n', front)
        self.assertIn('  package: source\n', (ROOT/'wizard.md').read_text())
    def test_runner_loads_every_part(self):
        ns = {}; exec((ROOT/'mcp/run.py').read_text(), {'__name__': 'runner', '__file__': str(ROOT/'mcp/run.py')}, ns)
        self.assertEqual(ns['PARTS'], ('front.py', 'tools.py', 'minimal_assets.py', 'relay.py', 'phone.py', 'readable.py', 'selfcheck.py', 'push_seal.py'))
        for name in ns['PARTS']:
            self.assertTrue((ROOT/'mcp'/name).is_file(), name)
        src = '\n\n'.join((ROOT/'mcp'/n).read_text() for n in ns['PARTS'])
        env = {'__name__': 'front_test'}; exec(compile(src, 'front', 'exec'), env)
        for name in ('notify', 'main', 'cron_relay_once', 'ingest_feed', 'MINIMAL_ASSETS', 'alert_hold'):
            self.assertIn(name, env)
        self.assertIn('notify', env['TOOLS'])
if __name__ == '__main__': unittest.main()
