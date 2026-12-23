"""Create disposable Compose definitions for Ghost privacy integration checks."""

import json

from tools import privacy_ghost_swap, restore_ghost_backup


def compose(directory, guard, control, label):
    environment = directory / ".env"
    environment.write_text("SYNTHETIC_FIXTURE=1\n")
    environment.chmod(0o600)
    secrets = directory / "secrets"
    secrets.mkdir(mode=0o700)
    for name in ("mysql_password", "mysql_root_password", "ghost.production.json"):
        path = secrets / name
        if name == "ghost.production.json":
            path.write_text(
                json.dumps(
                    {
                        "url": "http://127.0.0.1:2368",
                        "server": {"host": "0.0.0.0", "port": 2368},
                        "database": {
                            "client": "mysql",
                            "connection": {
                                "host": "mysql",
                                "user": "ghost",
                                "password": "synthetic",
                                "database": "ghost",
                            },
                        },
                    }
                )
            )
        else:
            path.write_text("synthetic\n")
        path.chmod(0o600)
    mounts = [
        {
            "type": "bind",
            "source": str(guard),
            "target": "/run/wtf-adsb-privacy-entrypoint.sh",
            "read_only": True,
        },
        {"type": "bind", "source": str(control), "target": "/run/wtf-adsb-privacy", "read_only": True},
    ]

    def file_mount(name, target):
        return {"type": "bind", "source": str(secrets / name), "target": target, "read_only": True}

    return {
        "services": {
            "mysql": {
                "image": restore_ghost_backup.MYSQL,
                "networks": ["database"],
                "entrypoint": ["/bin/sh", "/run/wtf-adsb-privacy-entrypoint.sh"],
                "command": privacy_ghost_swap.MYSQL_COMMAND,
                "environment": privacy_ghost_swap.SERVICE_ENV["mysql"],
                "labels": label,
                "volumes": [
                    *mounts,
                    {"type": "volume", "source": "mysql_data", "target": "/var/lib/mysql"},
                    file_mount("mysql_password", "/run/secrets/mysql_password"),
                    file_mount("mysql_root_password", "/run/secrets/mysql_root_password"),
                ],
            },
            "ghost": {
                "image": restore_ghost_backup.GHOST,
                "networks": ["database"],
                "entrypoint": ["/bin/sh", "/run/wtf-adsb-privacy-entrypoint.sh"],
                "command": ["node", "current/index.js"],
                "environment": privacy_ghost_swap.SERVICE_ENV["ghost"],
                "labels": label,
                "volumes": [
                    *mounts,
                    {"type": "volume", "source": "ghost_content", "target": "/var/lib/ghost/content"},
                    file_mount("ghost.production.json", "/var/lib/ghost/config.production.json"),
                ],
            },
        },
        "volumes": {"mysql_data": {"labels": label}, "ghost_content": {"labels": label}},
        "networks": {"database": {"internal": True, "labels": label}},
    }
