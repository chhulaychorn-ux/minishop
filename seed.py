"""Seed the initial admin user and sample products (idempotent & worker-safe)."""
import os

from sqlalchemy.exc import IntegrityError

from models import AdminUser, Product, db

SAMPLE_PRODUCTS = (
    ("Wireless Headphones", "Over-ear Bluetooth headphones with 30h battery life.", 79.99, 25,
     "https://picsum.photos/seed/headphones/600/400"),
    ("Mechanical Keyboard", "Compact 75% keyboard with tactile switches and RGB.", 99.5, 15,
     "https://picsum.photos/seed/keyboard/600/400"),
    ("Smart Watch", "Fitness tracking, heart-rate monitor and sleep analysis.", 149.0, 10,
     "https://picsum.photos/seed/watch/600/400"),
    ("Ceramic Coffee Mug", "Handmade 350ml mug, dishwasher safe.", 14.25, 60,
     "https://picsum.photos/seed/mug/600/400"),
    ("Canvas Backpack", "Water-resistant 20L backpack with laptop sleeve.", 54.9, 20,
     "https://picsum.photos/seed/backpack/600/400"),
    ("Desk Lamp", "Dimmable LED lamp with USB charging port.", 32.0, 0,
     "https://picsum.photos/seed/lamp/600/400"),
)


def seed_admin():
    """Create the first admin user from ADMIN_USERNAME / ADMIN_PASSWORD if none exist."""
    if AdminUser.query.first():
        return
    username = (os.getenv("ADMIN_USERNAME") or "admin").strip()
    password = os.getenv("ADMIN_PASSWORD") or "admin123"
    user = AdminUser(username=username)
    user.set_password(password)
    db.session.add(user)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()


def seed_products():
    """Insert sample products if the product table is empty (unless SEED_SAMPLE_PRODUCTS=0)."""
    if (os.getenv("SEED_SAMPLE_PRODUCTS") or "1").strip() == "0":
        return
    if Product.query.first():
        return
    for name, description, price, stock, image_url in SAMPLE_PRODUCTS:
        db.session.add(Product(
            name=name,
            description=description,
            price=price,
            stock=stock,
            image_url=image_url,
            is_active=True,
        ))
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()


if __name__ == "__main__":
    from app import app
    with app.app_context():
        seed_products()
        seed_admin()
    print("Seed complete.")
