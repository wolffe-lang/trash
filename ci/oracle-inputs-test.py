#!/usr/bin/env python3
"""ci/oracle-inputs-test.py: the oracle image's inputs (python3 only): every
file it installs, by digest, from more than one source, and an image built
with no network at all, restored from the Actions cache when it was built
before.

ci/oracle-inputs fetches the files ci/oracle-inputs.lock names into
ci/inputs/debs/, trying for each: the files already there (the Actions
cache), the archive's pool, Launchpad's librarian, then the lock's URI
(Ubuntu's snapshot archive for a .deb, PyPI for the four Python files). A
file is taken only when its size and digest are the lock's.
ci/oracle.Containerfile installs those files and nothing else, and
tools/in-container restores the image from TRASH_IMAGE_CACHE or else
fetches the inputs and builds it with no network. These rows run the
fetcher against a stand-in HTTP server, and tools/in-container against a
stand-in engine (nothing leaves the machine):

  warm        every file already present: no request at all
  no-snapshot the snapshot refuses, another source serves: the set completes
  pool-only   the librarian and the snapshot refuse, the pool serves
  none        every source refuses: FETCH-FAILURE naming the file and every
              source tried, exit 75, within the bounds
  pool-first  the archive's pool is asked first: it holds every version
              still current and is mirrored apart from the other two; a
              source that answers that it has no such file is not failing
  wrong-bytes a source serving other bytes is refused, the next one used
  skip        a source that fails two files in a row is asked last after
              that, so it costs nothing while another source gives, and is
              still asked for a file no other source gives
  budget      a set that outruns its budget ends in FETCH-FAILURE, exit 75
  stall       a source that never answers is ended at the per-file bound
  rounds      a file every source has failed is asked for again, source by
              source, while its own bound has room, and a later round's
              answer is taken; a source that said it does not hold the file
              is not asked again; no round outlasts the file's bound or the
              set's budget, and a later round's try is cut to the time the
              file has left; a file every source says it does not hold ends
              after one round
  provision   a missing image is fetched for, then built with no network;
              a fetch failure is exit 75 and builds nothing; a build failure
              is exit 1 and no fetch failure; a cached image is loaded and
              nothing is fetched or built; a built image is saved for the
              cache; the image's tag covers the recipe, the lock, the
              fetcher and the Python requirement files
  lock        the lock's lines are `SET URI FILE SIZE DIGEST`: each .deb
              from the recipe's snapshot by SHA512, one line a package, at
              the version ci/packages.lock holds; the four Python files from
              PyPI by the SHA-256 the requirement files pin
  offline     the recipe fetches nothing, installs only the locked files and
              tells pip to look nowhere else; the build has no network
  wiring      CI restores the image by its tag's files, else restores the
              inputs by the lock's digest; the image step makes the image
              and keeps it and a completed set of inputs; no gate step runs
              without an image
"""
import hashlib
import http.server
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FETCH = ROOT / 'ci' / 'oracle-inputs'
SNAP = '20261107T000000Z'


class Source:
    """A stand-in for one source: serves `files` (pool name -> bytes) at /<prefix>/...,
    or refuses (status), or stalls."""

    def __init__(self, case, files=None, status=200, stall=False, wrong=False, fail_first=0, stall_after=None):
        self.hits = 0
        files = files or {}
        me = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                me.hits += 1
                if me.hits <= fail_first:
                    self.send_response(503)
                    self.end_headers()
                    return
                if stall or (stall_after is not None and me.hits > stall_after):
                    time.sleep(30)
                    return
                name = self.path.rsplit('/', 1)[-1]
                body = files.get(name)
                if status != 200 or body is None:
                    self.send_response(status if status != 200 else 404)
                    self.end_headers()
                    return
                if wrong:
                    body = body[::-1]
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        case.addCleanup(self.httpd.server_close)
        case.addCleanup(self.httpd.shutdown)
        self.base = 'http://127.0.0.1:%d/' % self.httpd.server_address[1]


class Rig:
    def __init__(self, case, n=3):
        self.dir = Path(tempfile.mkdtemp(prefix='trash-inputs-test.'))
        case.addCleanup(shutil.rmtree, self.dir, True)
        self.files = {'pkg%d_1.0-1_amd64.deb' % i: ('deb %d ' % i).encode() * (50 + i) for i in range(n)}
        self.out = self.dir / 'inputs'

    def lock(self, snapshot_base):
        lines = ['# a test lock']
        for name, body in sorted(self.files.items()):
            uri = '%subuntu/%s/pool/main/p/pkg/%s' % (snapshot_base, SNAP, name)
            lines.append('oracle %s %s %d SHA512:%s' % (uri, name, len(body), hashlib.sha512(body).hexdigest()))
        p = self.dir / 'oracle-inputs.lock'
        p.write_text('\n'.join(lines) + '\n')
        return p

    def warm(self):
        (self.out / 'debs').mkdir(parents=True, exist_ok=True)
        for name, body in self.files.items():
            (self.out / 'debs' / name).write_bytes(body)

    def run(self, lock, librarian, archive, budget='60', file_seconds='3', pause='0', timeout=120, read='2'):
        env = dict(os.environ, ORACLE_INPUTS_PAUSE=pause, ORACLE_INPUTS_FILE_SECONDS=file_seconds,
                   ORACLE_INPUTS_READ_SECONDS=read)
        started = time.monotonic()
        p = subprocess.run([sys.executable, '-I', str(FETCH), 'fetch', '--lock', str(lock), '--set', 'oracle',
                            '--out', str(self.out), '--librarian', librarian, '--archive', archive,
                            '--budget', budget], capture_output=True, text=True, env=env, timeout=timeout)
        p.seconds = time.monotonic() - started
        p.all = p.stdout + p.stderr
        return p

    def complete(self):
        return all((self.out / 'debs' / n).is_file() and (self.out / 'debs' / n).read_bytes() == b
                   for n, b in self.files.items())


class Fetch(unittest.TestCase):
    def test_warm_run_asks_no_source(self):
        rig = Rig(self)
        lib, snap, pool = Source(self, rig.files), Source(self, rig.files), Source(self, rig.files)
        rig.warm()
        p = rig.run(rig.lock(snap.base), lib.base, pool.base + 'ubuntu/')
        self.assertEqual(p.returncode, 0, 'warm\n' + p.all)
        self.assertEqual(lib.hits + snap.hits + pool.hits, 0, 'warm-no-request')

    def test_no_snapshot_completes_from_the_librarian(self):
        rig = Rig(self)
        lib, snap, pool = Source(self, rig.files), Source(self, status=503), Source(self, status=503)
        p = rig.run(rig.lock(snap.base), lib.base, pool.base + 'ubuntu/')
        self.assertEqual(p.returncode, 0, 'no-snapshot\n' + p.all)
        self.assertTrue(rig.complete(), 'no-snapshot-complete')
        self.assertEqual(snap.hits, 0, 'no-snapshot-librarian-first')

    def test_pool_alone_completes(self):
        rig = Rig(self, n=2)
        lib, snap, pool = Source(self, status=503), Source(self, status=503), Source(self, rig.files)
        p = rig.run(rig.lock(snap.base), lib.base, pool.base + 'ubuntu/')
        self.assertEqual(p.returncode, 0, 'pool-only\n' + p.all)
        self.assertTrue(rig.complete(), 'pool-only-complete')

    def test_every_source_refused_is_named(self):
        rig = Rig(self, n=1)
        lib, snap, pool = Source(self, status=503), Source(self, status=503), Source(self, status=500)
        p = rig.run(rig.lock(snap.base), lib.base, pool.base + 'ubuntu/')
        self.assertEqual(p.returncode, 75, 'none\n' + p.all)
        self.assertRegex(p.all, r'FETCH-FAILURE oracle-inputs: pkg0_1\.0-1_amd64\.deb: cache, archive, librarian, snapshot',
                         'none-named')
        self.assertLess(p.seconds, 60, 'none-within-bounds')

    def test_the_pool_is_asked_first(self):
        rig = Rig(self)
        lib, snap, pool = Source(self, rig.files), Source(self, rig.files), Source(self, rig.files)
        p = rig.run(rig.lock(snap.base), lib.base, pool.base + 'ubuntu/')
        self.assertEqual(p.returncode, 0, 'pool-first\n' + p.all)
        self.assertEqual((pool.hits, lib.hits, snap.hits), (3, 0, 0), 'pool-first-only-the-pool')

    def test_not_found_is_not_a_failure(self):
        rig = Rig(self, n=4)
        lib, snap, pool = Source(self, rig.files), Source(self, status=503), Source(self, {})
        p = rig.run(rig.lock(snap.base), lib.base, pool.base + 'ubuntu/')
        self.assertEqual(p.returncode, 0, 'not-found\n' + p.all)
        self.assertEqual(pool.hits, 4, 'not-found-pool-still-asked-first')
        self.assertNotIn('archive asked last', p.all, 'not-found-not-counted')

    def test_wrong_bytes_are_refused(self):
        rig = Rig(self, n=1)
        lib, snap, pool = Source(self, rig.files, wrong=True), Source(self, rig.files), Source(self, status=503)
        p = rig.run(rig.lock(snap.base), lib.base, pool.base + 'ubuntu/')
        self.assertEqual(p.returncode, 0, 'wrong-bytes\n' + p.all)
        self.assertIn('MISMATCH pkg0_1.0-1_amd64.deb from librarian', p.all, 'wrong-bytes-named')
        self.assertTrue(rig.complete(), 'wrong-bytes-then-right')

    def test_a_failing_source_is_skipped_after_two(self):
        rig = Rig(self, n=4)
        lib, snap, pool = Source(self, status=503), Source(self, rig.files), Source(self, status=503)
        p = rig.run(rig.lock(snap.base), lib.base, pool.base + 'ubuntu/')
        self.assertEqual(p.returncode, 0, 'skip\n' + p.all)
        self.assertEqual(lib.hits, 2, 'skip-librarian-after-two')
        self.assertIn('librarian asked last from now on, after 2 consecutive failures', p.all, 'skip-named')

    def test_a_source_asked_last_is_still_asked(self):
        rig = Rig(self, n=4)
        names = sorted(rig.files)
        early = {n: rig.files[n] for n in names[:2]}
        lib, snap, pool = Source(self, rig.files, fail_first=2), Source(self, early), Source(self, status=503)
        p = rig.run(rig.lock(snap.base), lib.base, pool.base + 'ubuntu/')
        self.assertEqual(p.returncode, 0, 'last-still-asked\n' + p.all)
        self.assertTrue(rig.complete(), 'last-still-asked-complete')
        self.assertEqual(lib.hits, 4, 'last-still-asked-librarian-gave-the-rest')

    def test_budget_bounds_the_set(self):
        rig = Rig(self, n=4)
        lib, snap, pool = Source(self, stall=True), Source(self, stall=True), Source(self, stall=True)
        p = rig.run(rig.lock(snap.base), lib.base, pool.base + 'ubuntu/', budget='4', file_seconds='3')
        self.assertEqual(p.returncode, 75, 'budget\n' + p.all)
        self.assertIn('outran its 4 s budget', p.all, 'budget-named')
        self.assertLess(p.seconds, 30, 'budget-within')

    def test_stalled_source_is_ended_per_file(self):
        rig = Rig(self, n=1)
        lib, snap, pool = Source(self, stall=True), Source(self, rig.files), Source(self, status=503)
        p = rig.run(rig.lock(snap.base), lib.base, pool.base + 'ubuntu/', file_seconds='2')
        self.assertEqual(p.returncode, 0, 'stall\n' + p.all)
        self.assertLess(p.seconds, 20, 'stall-bounded')

    def test_a_second_round_gives_what_the_first_did_not(self):
        # R1: the librarian fails the first round and answers the second; the snapshot is out, the pool has none.
        rig = Rig(self, n=1)
        lib, snap, pool = Source(self, rig.files, fail_first=1), Source(self, status=503), Source(self, {})
        p = rig.run(rig.lock(snap.base), lib.base, pool.base + 'ubuntu/', file_seconds='10', pause='0.1')
        self.assertEqual(p.returncode, 0, 'round-two\n' + p.all)
        self.assertTrue(rig.complete(), 'round-two-complete')
        self.assertEqual(lib.hits, 2, 'round-two-librarian-asked-again')
        self.assertIn('round 2', p.all, 'round-two-named')

    def test_a_source_without_the_file_is_not_asked_again(self):
        # R2: the pool's 404 stands for every later round of that file.
        rig = Rig(self, n=1)
        lib, snap, pool = Source(self, status=503), Source(self, status=503), Source(self, {})
        p = rig.run(rig.lock(snap.base), lib.base, pool.base + 'ubuntu/', file_seconds='3', pause='0.1')
        self.assertEqual(p.returncode, 75, 'not-found-once\n' + p.all)
        self.assertEqual(pool.hits, 1, 'not-found-asked-once')

    def test_rounds_end_within_the_file_bound(self):
        # R3: every source fails at once; the rounds stop at the file's bound (plus at most one read bound).
        rig = Rig(self, n=1)
        lib, snap, pool = Source(self, status=503), Source(self, status=503), Source(self, status=500)
        p = rig.run(rig.lock(snap.base), lib.base, pool.base + 'ubuntu/', file_seconds='3', pause='0.1')
        self.assertEqual(p.returncode, 75, 'file-bound\n' + p.all)
        self.assertRegex(p.all, r'FETCH-FAILURE oracle-inputs: pkg0_1\.0-1_amd64\.deb: cache, archive, librarian, snapshot',
                         'file-bound-named')
        self.assertLess(p.seconds, 3 + 4 + 3, 'file-bound-holds')

    def test_a_later_round_try_ends_at_the_file_bound(self):
        # R6: the librarian fails the first round and never answers the second; its read wait (20 s) is far longer
        # than the file has left, and the try is cut to what is left.
        rig = Rig(self, n=1)
        lib, snap, pool = Source(self, fail_first=1, stall_after=1), Source(self, status=503), Source(self, {})
        p = rig.run(rig.lock(snap.base), lib.base, pool.base + 'ubuntu/', file_seconds='4', pause='0.01', read='10')
        self.assertEqual(p.returncode, 75, 'later-try\n' + p.all)
        self.assertIn('round 2', p.all, 'later-try-asked-again')
        self.assertEqual(lib.hits, 2, 'later-try-librarian-twice')
        self.assertLess(p.seconds, 4 + 2, 'later-try-ends-at-the-file-bound')

    def test_rounds_end_within_the_set_budget(self):
        # R4: the set's budget is shorter than the file's bound; no round starts past it.
        rig = Rig(self, n=1)
        lib, snap, pool = Source(self, status=503), Source(self, status=503), Source(self, status=500)
        p = rig.run(rig.lock(snap.base), lib.base, pool.base + 'ubuntu/', budget='2', file_seconds='30', pause='0.1')
        self.assertEqual(p.returncode, 75, 'set-budget\n' + p.all)
        self.assertLess(p.seconds, 2 + 4 + 3, 'set-budget-holds')

    def test_a_file_no_source_holds_ends_after_one_round(self):
        # R5: every remote source says it does not hold the file: nothing to ask again.
        rig = Rig(self, n=1)
        lib, snap, pool = Source(self, {}), Source(self, {}), Source(self, {})
        p = rig.run(rig.lock(snap.base), lib.base, pool.base + 'ubuntu/', file_seconds='30', pause='0.1')
        self.assertEqual(p.returncode, 75, 'all-not-found\n' + p.all)
        self.assertEqual((pool.hits, lib.hits, snap.hits), (1, 1, 1), 'all-not-found-one-round')
        self.assertLess(p.seconds, 10, 'all-not-found-fast')



NOWHERE = 'http://127.0.0.1:9/'
STUB = r"""#!/bin/sh
echo "$*" >> "$STUB_LOG"
case "$1" in
  image) [ -e "$STUB_DIR/have-image" ] && exit 0; exit 1 ;;
  build) [ "${STUB_BUILD:-ok}" = ok ] || { echo 'ERROR: failed to solve'; exit 1; }; : > "$STUB_DIR/have-image"; exit 0 ;;
  load) [ -s "$3" ] || exit 1; : > "$STUB_DIR/have-image"; exit 0 ;;
  save) printf 'a saved image\n' > "$3"; exit 0 ;;
  run) case "$*" in
         *oracle-packages.txt) cat "$STUB_DIR/packages" ;;
         *oracle-manifest.txt) cat "$STUB_DIR/manifest" ;;
       esac; exit 0 ;;
esac
exit 2
"""
TAG_FILES = ('ci/oracle.Containerfile', 'ci/oracle-inputs.lock', 'ci/oracle-inputs', 'ci/build-requirements.txt',
             'ci/oracle-sdist.txt', 'ci/oracle-requirements.txt', 'ci/oracle-wheel.txt')


class Provision(unittest.TestCase):
    """tools/in-container in a scratch trash root, with a stand-in engine and one locked input."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='trash-provision-test.'))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.root = self.dir / 'trash'
        for rel in ('tools/in-container', 'ci/oracle-inputs', 'ci/build-requirements.txt', 'ci/oracle-sdist.txt',
                    'ci/oracle-requirements.txt', 'ci/oracle-wheel.txt'):
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            if (ROOT / rel).is_file():
                shutil.copy2(ROOT / rel, self.root / rel)
        (self.root / 'ci' / 'oracle.Containerfile').write_text('FROM scratch\nCOPY ci/inputs/debs/ /pins/debs/\n')
        self.deb = b'a stand-in package\n'
        (self.root / 'ci' / 'oracle-inputs.lock').write_text(
            'oracle %subuntu/%s/pool/main/x/x/x_1_amd64.deb x_1_amd64.deb %d SHA512:%s\n' % (
                NOWHERE, SNAP, len(self.deb), hashlib.sha512(self.deb).hexdigest()))
        (self.root / 'ci' / 'inputs' / 'debs').mkdir(parents=True)
        (self.root / 'ci' / 'inputs' / 'debs' / 'x_1_amd64.deb').write_bytes(self.deb)
        for name, text in (('packages', 'x=1\n'), ('manifest', 'version 1\n')):
            (self.dir / name).write_text(text)
        (self.root / 'ci' / 'packages.lock').write_text('x=1\n')
        (self.root / 'ci' / 'oracle-manifest.lock').write_text('version 1\n')
        self.engine = self.dir / 'engine'
        self.engine.write_text(STUB)
        self.engine.chmod(0o755)
        self.log = self.dir / 'calls'
        self.cache = self.dir / 'image-cache'

    def run_it(self, build='ok', cache=False):
        env = dict(os.environ, TRASH_ENGINE=str(self.engine), STUB_LOG=str(self.log), STUB_DIR=str(self.dir),
                   STUB_BUILD=build, TRASH_PREPARE_ONLY='1', ORACLE_INPUTS_LIBRARIAN=NOWHERE,
                   ORACLE_INPUTS_ARCHIVE=NOWHERE, ORACLE_INPUTS_PAUSE='0', ORACLE_INPUTS_BUDGET='30',
                   ORACLE_INPUTS_FILE_SECONDS='2')
        for name in ('TRASH_IMAGE_CACHE', 'TRASH_IMAGE_PREFIX', 'TRASH_BOOTSTRAP', 'TRASH_CPUS'):
            env.pop(name, None)
        if cache:
            env['TRASH_IMAGE_CACHE'] = str(self.cache)
        p = subprocess.run(['bash', str(self.root / 'tools' / 'in-container')], capture_output=True, text=True,
                           env=env, timeout=120)
        p.all = p.stdout + p.stderr
        p.calls = self.log.read_text().splitlines() if self.log.exists() else []
        return p

    def builds(self, p):
        return [c for c in p.calls if c.startswith('build ')]

    def test_a_missing_image_is_fetched_then_built_offline(self):
        p = self.run_it()
        self.assertEqual(p.returncode, 0, 'provision-ok\n' + p.all)
        self.assertIn('FETCH OK', p.all, 'provision-fetched')
        self.assertEqual(len(self.builds(p)), 1, 'provision-one-build')
        self.assertIn('--network=none', self.builds(p)[0], 'provision-build-has-no-network')

    def test_a_fetch_failure_is_exit_75_and_builds_nothing(self):
        (self.root / 'ci' / 'inputs' / 'debs' / 'x_1_amd64.deb').unlink()
        p = self.run_it()
        self.assertEqual(p.returncode, 75, 'provision-fetch-failure-75\n' + p.all)
        self.assertRegex(p.all, r'(?m)^FETCH-FAILURE ', 'provision-fetch-failure-named-at-column-0')
        self.assertEqual(self.builds(p), [], 'provision-fetch-failure-no-build')

    def test_a_build_failure_is_exit_1_and_no_fetch_failure(self):
        p = self.run_it(build='broken')
        self.assertEqual(p.returncode, 1, 'provision-build-failure-1\n' + p.all)
        self.assertNotIn('FETCH-FAILURE', p.all, 'provision-build-failure-not-a-fetch')

    def test_a_cached_image_is_restored_and_nothing_fetched(self):
        self.cache.mkdir()
        (self.cache / 'oracle-image.tar').write_text('a saved image\n')
        (self.root / 'ci' / 'inputs' / 'debs' / 'x_1_amd64.deb').unlink()
        p = self.run_it(cache=True)
        self.assertEqual(p.returncode, 0, 'cache-restored-ok\n' + p.all)
        self.assertTrue(any(c.startswith('load -i ') for c in p.calls), 'cache-loaded %s' % p.calls)
        self.assertEqual(self.builds(p), [], 'cache-no-build')
        self.assertNotIn('FETCH', p.all, 'cache-no-fetch')

    def test_a_built_image_is_saved_for_the_cache(self):
        p = self.run_it(cache=True)
        self.assertEqual(p.returncode, 0, 'cache-save-ok\n' + p.all)
        self.assertEqual(len(self.builds(p)), 1, 'cache-save-one-build')
        self.assertTrue(any(c.startswith('save -o ') for c in p.calls), 'cache-saved %s' % p.calls)
        self.assertTrue((self.cache / 'oracle-image.tar').is_file(), 'cache-saved-under-its-name')
        self.assertEqual([f.name for f in self.cache.iterdir()], ['oracle-image.tar'], 'cache-no-partial-left')

    def test_the_tag_covers_the_recipe_the_lock_the_fetcher_and_the_requirements(self):
        def tag():
            self.log.unlink(missing_ok=True)
            (self.dir / 'have-image').unlink(missing_ok=True)
            p = self.run_it()
            return [c.split()[c.split().index('-t') + 1] for c in self.builds(p)]
        tags = [tag()]
        for rel in TAG_FILES:
            with open(self.root / rel, 'a') as f:
                f.write('# another line\n')
            tags.append(tag())
        self.assertTrue(all(tags), 'tag-builds %s' % tags)
        self.assertEqual(len({t[0] for t in tags}), len(TAG_FILES) + 1, 'tag-covers-every-input %s' % tags)


def lock_rows():
    return [l.split() for l in (ROOT / 'ci' / 'oracle-inputs.lock').read_text().splitlines()
            if l.strip() and not l.startswith('#')]


def pins(path):
    out = {}
    for line in (ROOT / path).read_text().splitlines():
        m = re.fullmatch(r'(\S+)==(\S+) --hash=sha256:([0-9a-f]{64})', line.strip())
        if m:
            out[m[1]] = (m[2], m[3])
    return out


class Repository(unittest.TestCase):
    def test_lock_shape(self):
        rows = lock_rows()
        self.assertTrue(rows, 'lock-not-empty')
        snaps, names, pypi = set(), [], []
        for r in rows:
            self.assertEqual(len(r), 5, 'lock-five-fields %s' % r)
            s, uri, name, size, digest = r
            self.assertEqual(s, 'oracle', 'lock-set')
            self.assertRegex(size, r'^\d+$', 'lock-size')
            if name.endswith('.deb'):
                m = re.match(r'^https://snapshot\.ubuntu\.com/ubuntu/(\d{8}T\d{6}Z)/pool/[a-z]+/[^/]+/[^/]+/([^/]+\.deb)$', uri)
                self.assertTrue(m, 'lock-uri %s' % uri)
                snaps.add(m[1])
                self.assertEqual(name.split('_')[0], m[2].split('_')[0], 'lock-file-is-the-uri %s' % name)
                self.assertRegex(digest, r'^SHA512:[0-9a-f]{128}$', 'lock-digest')
                names.append(name.split('_')[0])
            else:
                self.assertRegex(uri, r'^https://files\.pythonhosted\.org/packages/[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{60}/', 'lock-pypi-uri %s' % uri)
                self.assertEqual(uri.rsplit('/', 1)[1], name, 'lock-pypi-file-is-the-uri %s' % name)
                self.assertRegex(digest, r'^SHA256:[0-9a-f]{64}$', 'lock-pypi-digest')
                pypi.append(name)
        self.assertEqual(snaps, {(ROOT / 'ci' / 'apt-snapshot').read_text().strip()}, 'lock-the-recipe-snapshot')
        self.assertEqual(len(names), len(set(names)), 'lock-one-line-a-package')
        self.assertEqual(len(pypi), 4, 'lock-four-python-files %s' % pypi)

    def test_lock_is_the_package_lock(self):
        held = {}
        for line in (ROOT / 'ci' / 'packages.lock').read_text().splitlines():
            name, _, version = line.partition('=')
            held[name.split(':')[0]] = version.split(':', 1)[-1]
        for r in lock_rows():
            if r[2].endswith('.deb'):
                name, version = r[2].split('_')[:2]
                self.assertEqual(held.get(name), version.replace('%3a', ':').split(':', 1)[-1],
                                 'lock-version-is-the-package-lock %s' % r[2])
        wanted = [l.strip() for l in (ROOT / 'ci' / 'packages.txt').read_text().splitlines()
                  if l.strip() and not l.startswith('#')]
        names = {r[2].split('_')[0] for r in lock_rows() if r[2].endswith('.deb')}
        for name in wanted:
            self.assertIn(name, names, 'lock-holds-the-inventory %s' % name)

    def test_lock_python_files_are_the_pins(self):
        pinned = {}
        for path in ('ci/build-requirements.txt', 'ci/oracle-requirements.txt', 'ci/oracle-sdist.txt'):
            pinned.update(pins(path))
        self.assertEqual(sorted(pinned), ['psutil', 'setuptools', 'six', 'trash-cli'], 'pins-four %s' % sorted(pinned))
        got = {}
        for r in lock_rows():
            if not r[2].endswith('.deb'):
                got[r[4].split(':', 1)[1]] = r[2]
        for project, (version, digest) in pinned.items():
            self.assertIn(digest, got, 'pypi-lock-holds-the-pinned-digest %s' % project)
            self.assertTrue(got[digest].replace('_', '-').lower().startswith('%s-%s' % (project.lower(), version)),
                            'pypi-lock-file-is-the-pinned-version %s %s' % (project, got[digest]))

    def test_recipe_is_offline(self):
        text = '\n'.join(l for l in (ROOT / 'ci' / 'oracle.Containerfile').read_text().splitlines()
                         if not l.lstrip().startswith('#'))
        for word in ('apt-get update', 'curl ', 'wget ', 'http://', 'https://', 'ADD ', 'snapshot-'):
            self.assertNotIn(word, text, 'offline-recipe-fetches-nothing (%s)' % word)
        self.assertIn('COPY ci/inputs/debs/ /pins/debs/', text, 'offline-copies-the-locked-files')
        self.assertIn('/pins/debs/*.deb', text, 'offline-installs-the-locked-files')
        commands = re.findall(r'pip (?:install|wheel) [^;]*', text)
        self.assertEqual(len(commands), 4, 'offline-four-pip-commands %s' % commands)
        for c in commands:
            self.assertIn('--no-index', c, 'offline-pip-looks-nowhere-else %s' % c)
            self.assertIn('--require-hashes', c, 'offline-pip-holds-hashes %s' % c)
        self.assertIn('ci/inputs/', (ROOT / '.gitignore').read_text().splitlines(), 'offline-inputs-not-committed')
        wrapper = (ROOT / 'tools' / 'in-container').read_text()
        builds = re.findall(r'"\$engine" build [^\n]*', wrapper)
        self.assertTrue(builds and all('--network=none' in b for b in builds), 'offline-build-has-no-network %s' % builds)

    def test_workflow_wiring(self):
        text = (ROOT / '.github' / 'workflows' / 'ci.yml').read_text()
        linux = text.split('\n  linux:\n', 1)[1]
        limit = int(re.search(r'^    timeout-minutes: (\d+)$', linux, re.M)[1])
        parts = re.split(r'\n(?=      - )', linux)
        def find(pred):
            return [i for i, s in enumerate(parts) if pred(s)]
        restore_image = find(lambda s: 'actions/cache/restore@' in s and 'path: ${{ runner.temp }}/oracle-image' in s)
        restore = find(lambda s: 'actions/cache/restore@' in s and 'path: ci/inputs\n' in s + '\n')
        image = find(lambda s: re.search(r'^        run: bash tools/in-container$', s, re.M) and 'TRASH_PREPARE_ONLY' in s)
        save_image = find(lambda s: 'actions/cache/save@' in s and 'path: ${{ runner.temp }}/oracle-image' in s)
        save = find(lambda s: 'actions/cache/save@' in s and 'path: ci/inputs\n' in s + '\n')
        gate = find(lambda s: re.search(r'^        run: bash tools/in-container$', s, re.M) and 'TRASH_PREPARE_ONLY' not in s)
        self.assertTrue(restore_image and restore and image and save_image and save and gate, 'wiring-steps')
        self.assertTrue(restore_image[0] < restore[0] < image[0] < save_image[0] < gate[0] and image[0] < save[0] < gate[0],
                        'wiring-order')
        self.assertIn('        id: image\n', parts[image[0]], 'wiring-image-step-named')
        self.assertIn("TRASH_PREPARE_ONLY: '1'", parts[image[0]], 'wiring-image-step-makes-only-the-image')
        self.assertIn('TRASH_IMAGE_CACHE: ${{ runner.temp }}/oracle-image', parts[image[0]], 'wiring-image-step-uses-the-cache')
        wrapper = (ROOT / 'tools' / 'in-container').read_text()
        key_line = wrapper.split('key=$(cat ', 1)[1].split('| sha256sum', 1)[0]
        tag_files = sorted(re.findall(r'"\$root/([^"]+)"', key_line))
        self.assertEqual(tag_files, sorted(TAG_FILES), 'wiring-the-tag-files-are-the-rows')
        ikey = re.search(r"key: trash-oracle-image-\$\{\{ hashFiles\(([^)]*)\) \}\}", parts[restore_image[0]])
        self.assertTrue(ikey, 'wiring-image-key')
        self.assertEqual(sorted(re.findall(r"'([^']+)'", ikey[1])), tag_files, 'wiring-image-key-is-the-tag-files')
        self.assertIn('key: ${{ steps.image-cache.outputs.cache-primary-key }}', parts[save_image[0]], 'wiring-image-saved-under-its-key')
        self.assertIn("steps.image-cache.outputs.cache-hit != 'true'", parts[save_image[0]], 'wiring-image-saved-only-when-built')
        self.assertIn("steps.image-cache.outputs.cache-hit != 'true'", parts[restore[0]], 'wiring-inputs-only-for-a-build')
        key = "trash-oracle-inputs-${{ hashFiles('ci/oracle-inputs.lock') }}"
        self.assertIn('key: ' + key, parts[restore[0]], 'wiring-inputs-keyed-by-the-lock')
        self.assertIn('key: ' + key, parts[save[0]], 'wiring-inputs-saved-under-the-lock')
        self.assertIn("hashFiles('ci/inputs/sources.txt') != ''", parts[save[0]], 'wiring-save-only-a-complete-set')
        self.assertIn('!cancelled()', parts[save[0]], 'wiring-save-even-when-the-build-fails')
        m = re.search(r'^        if: (.*)$', parts[gate[0]], re.M)
        self.assertTrue(m and "steps.image.outcome == 'success'" in m[1], 'wiring-no-gate-without-an-image')
        step = re.search(r'^        timeout-minutes: (\d+)$', parts[image[0]], re.M)
        self.assertTrue(step and int(step[1]) * 60 >= 1800 + 300, 'wiring-image-step-covers-the-fetch')
        self.assertGreaterEqual(limit, int(step[1]) + 10, 'wiring-job-covers-the-image-step')


if __name__ == '__main__':
    unittest.main(verbosity=2)
