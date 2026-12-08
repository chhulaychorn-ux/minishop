"""Create an admin user or reset a password.

Usage:  python create_admin.py <username> <password>
"""
import sys

from app import app
from models import AdminUser, db

if len(sys.argv) != 3:
    sys.exit(__doc__)

username, password = sys.argv[1], sys.argv[2]
with app.app_context():
    user = AdminUser.query.filter_by(username=username).first()
    created = user is None
    if created:
        user = AdminUser(username=username)
        db.session.add(user)
    user.set_password(password)
    db.session.commit()
    print(("Created" if created else "Updated password for"), "admin:", username)
