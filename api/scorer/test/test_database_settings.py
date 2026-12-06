import json
import os
import subprocess
import sys


def database_settings(**env):
    environment = {
        key: value
        for key, value in os.environ.items()
        if key != "DISABLE_SERVER_SIDE_CURSORS"
    }
    environment.update(
        DJANGO_SETTINGS_MODULE="scorer.settings",
        READ_REPLICA_0_URL="postgres://u:p@direct-host:5432/db",
        **env,
    )
    output = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, django; django.setup(); from django.conf import settings; "
            "print(json.dumps({alias: {'cursors': db.get('DISABLE_SERVER_SIDE_CURSORS'), "
            "'host': db.get('HOST')} for alias, db in settings.DATABASES.items()}))",
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return json.loads(output.strip().splitlines()[-1])


def test_server_side_cursors_stay_on_by_default():
    databases = database_settings()

    assert all(not db["cursors"] for db in databases.values())


def test_pooled_aliases_disable_server_side_cursors_and_replicas_keep_them():
    databases = database_settings(DISABLE_SERVER_SIDE_CURSORS="true")

    assert databases["default"]["cursors"] is True
    assert databases["data_model"]["cursors"] is True
    assert not databases["read_replica_0"]["cursors"]
    assert not databases["read_replica_analytics"]["cursors"]
    assert databases["read_replica_0"]["host"] == "direct-host"
