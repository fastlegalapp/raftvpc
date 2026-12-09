"""python3 -m naav                     run the server
python3 -m naav admin EMAIL         create an admin (or make EMAIL an admin); asks for the
                                    password, or reads NAAV_ADMIN_PASSWORD
"""

import getpass
import os
import sys

from .server import main

if sys.argv[1:2] == ["admin"]:
    if len(sys.argv) != 3:
        sys.exit("usage: python3 -m naav admin EMAIL")
    from . import config as settings
    from .errors import ApiError
    from .server import build

    password = os.environ.get("NAAV_ADMIN_PASSWORD") or getpass.getpass("Password: ")
    service = build(settings.load())
    try:
        service.ensure_admin(sys.argv[2], password)
    except ApiError as error:
        sys.exit(error.message)
    print(f"{sys.argv[2]} is an admin of this Naav server.")
else:
    main()
