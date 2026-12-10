"""An image prefix keeps independent oracle builds apart."""
import os
import shutil
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parent.parent
tmp = root / 'target' / 'tmp'
tmp.mkdir(parents=True, exist_ok=True)
with tempfile.TemporaryDirectory(dir=tmp) as work:
    work = Path(work)
    engine = work / 'engine'
    capture = work / 'capture'
    engine.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CAPTURE"\nexit 1\n')
    engine.chmod(0o755)
    fixture = work / 'fixture'
    (fixture / 'tools').mkdir(parents=True)
    shutil.copytree(root / 'ci', fixture / 'ci', ignore=shutil.ignore_patterns('inputs'))
    shutil.copy2(root / 'tools/in-container', fixture / 'tools/in-container')
    # No input is reachable, so the missing image's fetch ends at once and nothing leaves the machine.
    nowhere = 'http://127.0.0.1:9/'
    (fixture / 'ci/oracle-inputs.lock').write_text(
        'oracle %subuntu/20261107T000000Z/pool/main/x/x/x_1_amd64.deb x_1_amd64.deb 1 SHA512:%s\n' % (nowhere, '0' * 128))
    env = dict(os.environ, TRASH_ENGINE=str(engine), TRASH_IMAGE_PREFIX='test-oracle', CAPTURE=str(capture),
               ORACLE_INPUTS_LIBRARIAN=nowhere, ORACLE_INPUTS_ARCHIVE=nowhere, ORACLE_INPUTS_PAUSE='0',
               ORACLE_INPUTS_BUDGET='10', ORACLE_INPUTS_FILE_SECONDS='2')
    env.pop('TRASH_IMAGE_CACHE', None)
    result = subprocess.run(['bash', str(fixture / 'tools/in-container')], cwd=fixture, env=env,
                            text=True, capture_output=True)
    assert result.returncode != 0, 'the fake engine must stop the build'
    first = capture.read_text().splitlines()[0]
    assert first.startswith('image inspect test-oracle:'), first
print('PASS oracle image prefix')
