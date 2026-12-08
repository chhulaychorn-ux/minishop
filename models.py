from datetime import datetime, timezone

from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import check_password_hash, generate_password_hash

db = SQLAlchemy()


class AdminUser(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class Product(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    description = db.Column(db.Text, default="")
    price = db.Column(db.Float, nullable=False)
    stock = db.Column(db.Integer, nullable=False, default=0)
    image_url = db.Column(db.String(500), default="")
    is_active = db.Column(db.Boolean, nullable=False, default=True)


class Customer(db.Model):
    __tablename__ = "customer"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class Order(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey("customer.id"), nullable=True)  # NULL = guest
    customer_name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(120), nullable=False)
    phone = db.Column(db.String(40), nullable=False)
    address = db.Column(db.Text, nullable=False)
    total = db.Column(db.Float, nullable=False, default=0)
    payment_method = db.Column(db.String(20))   # "aba_payway"
    payment_status = db.Column(db.String(20))   # "pending" | "paid" | "failed" | "cancelled" | "refunded"
    payment_ref = db.Column(db.String(40))
    payment_apv = db.Column(db.String(40))      # ABA PayWay approval code
    card_brand = db.Column(db.String(20))       # legacy column kept for DB compatibility
    card_last4 = db.Column(db.String(4))        # legacy column kept for DB compatibility
    # Naive UTC timestamp; works identically on SQLite and PostgreSQL.
    created_at = db.Column(
        db.DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc).replace(tzinfo=None),
    )
    items = db.relationship(
        "OrderItem", backref="order", cascade="all, delete-orphan"
    )
    transactions = db.relationship(
        "PaymentTransaction",
        backref="order",
        order_by="PaymentTransaction.id.desc()",
        cascade="all, delete-orphan",
    )

    @property
    def latest_transaction(self):
        return self.transactions[0] if self.transactions else None

    @property
    def payment_text(self):
        if self.payment_method == "aba_payway":
            return "ABA PayWay (KHQR)"
        return self.payment_method or "—"


class PaymentTransaction(db.Model):
    """Persistent audit log of every ABA PayWay payment / QR attempt."""
    __tablename__ = "payment_transaction"
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("order.id"), nullable=True, index=True)
    tran_id = db.Column(db.String(40), unique=True, nullable=False, index=True)
    payment_option = db.Column(db.String(30), nullable=False, default="abapay_khqr")
    amount = db.Column(db.Float, nullable=False, default=0)
    currency = db.Column(db.String(10), nullable=False, default="USD")
    status = db.Column(db.String(20), nullable=False, default="pending")
    payway_status = db.Column(db.String(40), default="PENDING")
    apv = db.Column(db.String(40), default="")
    bank_ref = db.Column(db.String(64), default="")
    payer_account = db.Column(db.String(64), default="")
    outlet_name = db.Column(db.String(120), default="")
    qr_string = db.Column(db.Text, default="")
    qr_image = db.Column(db.Text, default="")
    abapay_deeplink = db.Column(db.Text, default="")
    expires_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(
        db.DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc).replace(tzinfo=None),
    )
    updated_at = db.Column(
        db.DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc).replace(tzinfo=None),
        onupdate=lambda: datetime.now(timezone.utc).replace(tzinfo=None),
    )

    @property
    def is_expired(self):
        if not self.expires_at:
            return False
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        return now >= self.expires_at

    @property
    def expires_in_seconds(self):
        if not self.expires_at:
            return 0
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        return max(0, int((self.expires_at - now).total_seconds()))


class OrderItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("order.id"), nullable=False)
    product_id = db.Column(db.Integer, db.ForeignKey("product.id"), nullable=True)
    product_name = db.Column(db.String(120), nullable=False)  # snapshot
    unit_price = db.Column(db.Float, nullable=False)  # snapshot
    quantity = db.Column(db.Integer, nullable=False)

    @property
    def subtotal(self):
        return self.unit_price * self.quantity
