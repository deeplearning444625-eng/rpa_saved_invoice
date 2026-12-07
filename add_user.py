"""Create or change a login user.

Usage:
    python add_user.py kiet
    python add_user.py            (asks for the username)
    python add_user.py kiet --delete
"""
import getpass
import json
import sys

from auth import USERS_FILE, hash_password, load_users

args = [a for a in sys.argv[1:] if not a.startswith("--")]
delete = "--delete" in sys.argv

username = args[0].strip() if args else input("Username: ").strip()
if not username:
    sys.exit("Username cannot be empty.")

users = load_users()

if delete:
    if users.pop(username, None) is None:
        sys.exit(f"User '{username}' not found.")
    USERS_FILE.write_text(json.dumps(users, indent=2), "utf-8")
    print(f"Deleted user '{username}'")
    sys.exit(0)

password = getpass.getpass("Password: ")
confirm = getpass.getpass("Confirm password: ")
if password != confirm:
    sys.exit("Passwords do not match.")
if len(password) < 6:
    sys.exit("Password must be at least 6 characters.")

users[username] = hash_password(password)
USERS_FILE.write_text(json.dumps(users, indent=2), "utf-8")
print(f"Saved user '{username}' to {USERS_FILE}")
