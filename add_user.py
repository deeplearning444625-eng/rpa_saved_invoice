"""Create or change a login user.

Usage:
    python add_user.py kiet            -> saves to users.json (local / own server)
    python add_user.py kiet --hash     -> prints a line to paste into Streamlit Secrets
    python add_user.py kiet --delete   -> removes the user from users.json
"""
import getpass
import json
import sys

from auth import USERS_FILE, hash_password

args = [a for a in sys.argv[1:] if not a.startswith("--")]
username = args[0].strip() if args else input("Username: ").strip()
if not username:
    sys.exit("Username cannot be empty.")


def read_file_users() -> dict:
    if USERS_FILE.exists():
        return json.loads(USERS_FILE.read_text("utf-8"))
    return {}


if "--delete" in sys.argv:
    users = read_file_users()
    if users.pop(username, None) is None:
        sys.exit(f"User '{username}' not found in users.json.")
    USERS_FILE.write_text(json.dumps(users, indent=2), "utf-8")
    print(f"Deleted user '{username}'")
    sys.exit(0)

password = getpass.getpass("Password: ")
confirm = getpass.getpass("Confirm password: ")
if password != confirm:
    sys.exit("Passwords do not match.")
if len(password) < 6:
    sys.exit("Password must be at least 6 characters.")

hashed = hash_password(password)

if "--hash" in sys.argv:
    print("\nPaste this under [auth_users] in Streamlit Secrets:\n")
    print(f'{username} = "{hashed}"')
else:
    users = read_file_users()
    users[username] = hashed
    USERS_FILE.write_text(json.dumps(users, indent=2), "utf-8")
    print(f"Saved user '{username}' to {USERS_FILE}")
