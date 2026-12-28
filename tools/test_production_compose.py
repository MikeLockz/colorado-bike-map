#!/usr/bin/env python3
"""Exercise production mount/permission/network/startup definitions on a clean CI VM."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import urllib.error
import urllib.request


def run(command, timeout=60):
    return subprocess.run(command, check=True, timeout=timeout)


def main():
    # These exact absolute locations are production's declared host boundary.
    # Never initialize or replace data on a real host or a reused developer VM.
    if os.environ.get('GITHUB_ACTIONS') != 'true' or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted':
        raise SystemExit('Disposable GitHub-hosted runner required')
    destination=Path('/srv/lockdev-apps/data/colorado-bike-map')
    if destination.exists():
        raise SystemExit('Refusing an existing application data directory')
    run(['sudo','install','-d','-m','700','/etc/lockdev-apps/colorado-bike-map'])
    run(['sudo','install','-d','-m','755',str(destination)])
    run(['sudo','install','-d','-o','10001','-g','10001','-m','750',str(destination/'graphs')])
    seed_dir_raw = os.environ.get('COLORADO_BIKE_MAP_GRAPH_CACHE_SEED', '').strip()
    seed_dir = Path(seed_dir_raw) if seed_dir_raw else None
    if seed_dir and seed_dir.is_dir():
        seeded = 0
        for pattern in ('*.graph-cache.pkl', '*.graph-cache.bin'):
            for item in sorted(seed_dir.glob(pattern)):
                if item.is_file() and not item.is_symlink():
                    run(['sudo','install','-o','10001','-g','10001','-m','640',str(item),str(destination/'graphs'/item.name)])
                    seeded += 1
        if seeded:
            print(f'Seeded {seeded} CI graph cache file(s) from {seed_dir}')
    with tempfile.TemporaryDirectory(prefix='colorado-bike-map-compose-check-') as temporary:
        root=Path(temporary)
        (root/'oidc.json').write_text(json.dumps({'client_id':'colorado-bike-map-lockdev','client_secret':'disposable-not-a-real-provider-credential-00000000'}))
        run(['sudo','install','-m','600',str(root/'oidc.json'),'/etc/lockdev-apps/colorado-bike-map/oidc.json'])
        disposable_analytics_token='disposable-analytics-summary-token-00000000'
        (root/'analytics-summary-token').write_text(disposable_analytics_token+'\n')
        run(['sudo','install','-o','10001','-g','10001','-m','400',str(root/'analytics-summary-token'),'/etc/lockdev-apps/colorado-bike-map/analytics-summary-token'])
        if os.environ.get('COLORADO_BIKE_MAP_USE_PREBUILT_IMAGES') != '1':
            for component,file in [('backend','Dockerfile.production'),('frontend','Dockerfile.frontend'),('pocketbase','Dockerfile.pocketbase')]:
                run(['docker','buildx','build','--load','-f',file,'-t','colorado-bike-map-compose-check:'+component,'.'],300)
        environment=root/'release.env'
        environment.write_text('\n'.join('COLORADO_BIKE_MAP_'+component.upper()+'_IMAGE=colorado-bike-map-compose-check:'+component for component in ['backend','frontend','pocketbase'])+'\n')
        for network in ['lockdev-apps-ingress','lockdev-apps-metrics']:
            run(['docker','network','create','--internal',network])
        compose=['docker','compose','--env-file',str(environment),'-f','compose.production.yml']
        try:
            run(compose+['config','-q'])
            run(compose+['up','-d','--no-build','--wait','--wait-timeout','420'],450)
            for region in ['front_range','boulder','broomfield']:
                run(compose+['exec','-T','colorado-bike-map-frontend','wget','-q','-O','/dev/null','http://127.0.0.1:8080/api/health?region='+region])
            frontend=subprocess.check_output(compose+['ps','-q','colorado-bike-map-frontend'],text=True).strip()
            address=json.loads(subprocess.check_output(['docker','inspect',frontend]))[0]['NetworkSettings']['Networks']['lockdev-apps-ingress']['IPAddress']
            if os.environ.get('COLORADO_BIKE_MAP_SKIP_CORRIDOR_ROUTES') == '1':
                print('Skipping golden corridor route regression suite (non-routing change)')
            else:
                run(['python3','tools/test_corridor_routes.py','--api-base','http://'+address+':8080/api'],180)
            def status(path):
                try:
                    with urllib.request.urlopen('http://'+address+':8080'+path,timeout=5) as response:
                        return response.status
                except urllib.error.HTTPError as error:return error.code
            assert status('/pb/api/health')==200
            assert status('/pb/api/collections/users/auth-methods')==200
            for theme in ('dark', 'daylight'):
                with urllib.request.urlopen(f'http://{address}:8080/map-styles/{theme}.json', timeout=5) as resp:
                    assert resp.status == 200
                    style_doc = json.loads(resp.read().decode('utf-8'))
                    assert style_doc.get('version') == 8
                    assert 'bike-routes' in style_doc.get('sources', {})
                    assert style_doc['sources']['bike-routes']['url'].startswith('https://bike.lockdev.com/tiles/')
            with urllib.request.urlopen(f'http://{address}:8080/api/config', timeout=5) as resp:
                assert resp.status == 200
                cfg = json.loads(resp.read().decode('utf-8'))
                br_version = cfg.get('tile_versions', {}).get('bike_routes')
                assert br_version and br_version.startswith('br-'), f'Missing bike-routes tile version: {cfg.get("tile_versions")}'
            with urllib.request.urlopen(f'http://{address}:8080/tiles/{br_version}/bike-routes/tilejson.json', timeout=5) as resp:
                assert resp.status == 200
                assert 'immutable' in (resp.headers.get('Cache-Control') or '')
            with urllib.request.urlopen(f'http://{address}:8080/tiles/{br_version}/bike-routes/12/850/1551.pbf', timeout=5) as resp:
                assert resp.status == 200
                assert resp.headers.get('Content-Type') == 'application/vnd.mapbox-vector-tile'
                assert resp.headers.get('Content-Encoding') == 'gzip'
                assert 'immutable' in (resp.headers.get('Cache-Control') or '')
            assert status(f'/tiles/{br_version}/bike-routes/12/0/0.pbf') == 204
            query="import sqlite3,json; db=sqlite3.connect('file:/srv/lockdev-apps/data/colorado-bike-map/pocketbase/data.db?mode=ro',uri=True); print(json.dumps([r[0] for r in db.execute(\"select id from _collections where name in ('navigation_routes','navigation_ticks','place_search_events','route_analytics_events','user_api_tokens','_superusers')\")]))"
            ids=json.loads(subprocess.check_output(['sudo','python3','-c',query]))
            for name in ['navigation_routes','navigation_ticks','place_search_events','route_analytics_events','user_api_tokens','_superusers',*ids]:
                assert status('/pb/api/collections/'+name+'/records')==404, 'Direct data collection exposed: '+name
            for path in ['/internal/metrics','/internal/analytics-summary','/pb/_/','/pb/api/settings','/pb/api/collections','/pb/api/batch','/pb/api/backups','/pb/api/files/anything',
                         '/pb/api/collections/users/impersonate/fixtureexisting']:
                assert status(path)==404, 'Non-client PocketBase/internal API exposed: '+path
            backend=subprocess.check_output(compose+['ps','-q','colorado-bike-map-backend'],text=True).strip()
            backend_address=json.loads(subprocess.check_output(['docker','inspect',backend]))[0]['NetworkSettings']['Networks']['lockdev-apps-metrics']['IPAddress']
            def backend_status(path, headers=None):
                req=urllib.request.Request('http://'+backend_address+':3001'+path, headers=headers or {})
                try:
                    with urllib.request.urlopen(req, timeout=5) as response:
                        return response.status
                except urllib.error.HTTPError as error:
                    return error.code
            assert backend_status('/internal/analytics-summary')==401, 'Analytics summary allowed without auth'
            assert backend_status('/internal/analytics-summary', {'Authorization':'Bearer wrong-token-000000000000'})==401, 'Analytics summary allowed wrong token'
            assert backend_status('/internal/analytics-summary', {'Authorization':'Bearer '+disposable_analytics_token})==200, 'Analytics summary rejected valid token'
            if seed_dir is not None:
                seed_dir.mkdir(parents=True, exist_ok=True)
                export_script = (
                    "import os, shutil, sys; from pathlib import Path; "
                    "src, dst, uid, gid = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]); "
                    "names = []; "
                    "\nfor pat in ('*.graph-cache.pkl', '*.graph-cache.bin'):\n"
                    "    for item in sorted(src.glob(pat)):\n"
                    "        if item.is_file() and not item.is_symlink():\n"
                    "            target = dst / item.name\n"
                    "            shutil.copyfile(item, target)\n"
                    "            os.chown(target, uid, gid)\n"
                    "            os.chmod(target, 0o644)\n"
                    "            names.append(item.name)\n"
                    "print(len(names))"
                )
                exported = int(
                    subprocess.check_output(
                        ['sudo', 'python3', '-c', export_script, str(destination / 'graphs'), str(seed_dir), str(os.getuid()), str(os.getgid())],
                        text=True,
                        timeout=60,
                    ).strip()
                )
                assert exported > 0, f'Expected verified graph cache files in {destination / "graphs"}, exported 0'
                print(f'Exported {exported} verified graph cache file(s) to {seed_dir}')
        finally:
            # Avoid PocketBase logs: first-run administrative URLs contain tokens.
            run(compose+['ps','--all'])
            run(compose+['down','--timeout','20'],60)
            for network in ['lockdev-apps-ingress','lockdev-apps-metrics']:
                run(['docker','network','rm',network])


if __name__=='__main__':main()
