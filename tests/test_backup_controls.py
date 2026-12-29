from pathlib import Path
from flask import Flask,render_template
import pytest

@pytest.mark.parametrize('cloud',[True,False])
def test_backup_controls(cloud):
    web=Flask(__name__,template_folder=str(Path(__file__).resolve().parents[1]/'templates'))
    with web.test_request_context('/'):
        html=render_template('index.html',cloud_storage=cloud)
    for target in ['/api/backup/zip','/api/export/db','restoreZipBtn','restoreZipFile']:
        assert (target in html) != cloud
    assert '/api/export/blobs' not in html and 'Full JSON with files' in html
    assert '/api/export/json' in html
    assert all(x in html for x in ['tagValue','tagSnippet','fastagCopyUrlBtn'])
