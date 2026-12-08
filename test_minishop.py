"""End-to-end tests. Run: python -m unittest -v test_minishop

Runs against PostgreSQL (the server in DATABASE_URL from .env) using a dedicated
`minishop_test` database that is dropped and recreated on every run, so your real
`minishop` data is never touched. Override with TEST_DATABASE_URL, or point it at
your real DB name if you really want that. Falls back to temp SQLite if no PG URL."""
import os
import tempfile
import unittest
from unittest import mock

from dotenv import load_dotenv
from sqlalchemy.engine import make_url

load_dotenv()


def _test_db_url():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        base = (os.getenv("DATABASE_URL") or "").strip()
        if base.startswith("postgres"):
            base = base.replace("postgres://", "postgresql://", 1)
            u = make_url(base)
            if u.drivername == "postgresql":
                u = u.set(drivername="postgresql+psycopg")
            url = u.set(database="minishop_test").render_as_string(hide_password=False)
    if url and url.startswith("postgres"):
        import psycopg
        u = make_url(url)
        with psycopg.connect(host=u.host, port=u.port or 5432, user=u.username,
                             password=u.password, dbname="postgres", autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{u.database}" WITH (FORCE)')
            conn.execute(f'CREATE DATABASE "{u.database}"')
        return url
    return "sqlite:///" + os.path.join(tempfile.mkdtemp(), "test.db").replace("\\", "/")


os.environ["DATABASE_URL"] = _test_db_url()
os.environ["ADMIN_USERNAME"] = "boss"
os.environ["ADMIN_PASSWORD"] = "pw"
os.environ["TELEGRAM_BOT_TOKEN"] = "TOK"
os.environ["TELEGRAM_CHAT_ID"] = "42"
os.environ["PAYWAY_MERCHANT_ID"] = "ec_test"
os.environ["PAYWAY_API_KEY"] = "test_secret_key"
os.environ["PAYWAY_API_URL"] = "https://checkout-sandbox.payway.com.kh/api/payment-gateway/v1/payments/purchase"
os.environ["PAYWAY_CHECKOUT_MODE"] = "qr"

from app import app, db  # noqa: E402
from models import Order, Product  # noqa: E402

app.config["TESTING"] = True
FORM = {"name": "Jane", "email": "jane@example.com", "phone": "0123456789", "address": "1 Main St"}


def _fake_purchase(tran_id="MS1T000001ABCDEF"):
    return {
        "ok": True,
        "mode": "qr",
        "tran_id": tran_id,
        "qr_image": "data:image/png;base64,iVBORw0KGgo=",
        "qr_string": "000201010212...",
        "abapay_deeplink": "abamobilebank://ababank.com?type=payway&qrcode=test",
    }


class ShopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ctx = app.app_context()
        cls.ctx.push()

    @classmethod
    def tearDownClass(cls):
        db.session.remove()
        cls.ctx.pop()

    def setUp(self):
        self.c = app.test_client()

    def admin(self):
        self.c.post("/admin/login", data={"username": "boss", "password": "pw"})

    def checkout_aba(self, client=None, data=None, tran_id=None, approve=True):
        """Place an order via ABA PayWay (mocked) and optionally confirm it as paid."""
        cli = client or self.c
        tid = tran_id or f"MST{Order.query.count() + 1}ABCDEF"
        with mock.patch("aba_payway.create_purchase", return_value=_fake_purchase(tid)):
            r = cli.post("/checkout", data=data or FORM)
        self.assertEqual(r.status_code, 302)
        oid = int(r.headers["Location"].rsplit("/", 1)[1])
        if approve:
            o = db.session.get(Order, oid)
            approved = {"ok": True, "paid": True, "status": "paid", "status_code": 0,
                        "payway_status": "APPROVED", "apv": "APV0001", "amount": o.total}
            with mock.patch("aba_payway.check_transaction", return_value=approved), \
                    mock.patch("telegram_service.requests.post") as tg:
                tg.return_value.ok = True
                cli.get(f"/api/payway/status/{oid}")
        return oid, r

    # ---- public ----
    def test_home_lists_products_with_actions(self):
        r = self.c.get("/")
        html = r.get_data(as_text=True)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Wireless Headphones", html)
        self.assertIn("$79.99", html)
        self.assertIn("Over-ear Bluetooth", html)
        self.assertIn("View Detail", html)
        self.assertIn("Add to Cart", html)

    def test_detail_page(self):
        html = self.c.get("/product/1").get_data(as_text=True)
        self.assertIn('name="quantity"', html)
        self.assertIn("Add to Cart", html)
        self.assertEqual(self.c.get("/product/9999").status_code, 404)

    def test_cart_add_update_remove_and_badge(self):
        self.c.post("/cart/add/1", data={"quantity": 2})
        self.c.post("/cart/add/4", data={"quantity": 1})
        html = self.c.get("/cart").get_data(as_text=True)
        self.assertIn("$%.2f" % (79.99 * 2 + 14.25), html)
        self.assertIn(">3</span>", html)  # navbar badge
        self.c.post("/cart/update/1", data={"quantity": 1})
        self.assertIn("$94.24", self.c.get("/cart").get_data(as_text=True))
        self.c.post("/cart/remove/1")
        self.c.post("/cart/remove/4")
        self.assertIn("Your cart is empty", self.c.get("/cart").get_data(as_text=True))

    def test_out_of_stock_and_overstock_rejected(self):
        self.c.post("/cart/add/6", data={"quantity": 1})  # lamp, stock 0
        self.assertEqual(self.c.get("/cart").get_data(as_text=True).count("Desk Lamp"), 0)
        self.c.post("/cart/add/1", data={"quantity": 9999})
        with self.c.session_transaction() as s:
            self.assertLessEqual(s["cart"]["1"], 25)

    def test_checkout_empty_cart_redirects(self):
        self.assertEqual(self.c.get("/checkout").status_code, 302)

    def test_checkout_validation(self):
        self.c.post("/cart/add/4", data={"quantity": 1})
        n = Order.query.count()
        bad = dict(FORM, email="nope")
        r = self.c.post("/checkout", data=bad)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Order.query.count(), n)

    def test_full_checkout_saves_order_notifies_telegram(self):
        with app.app_context():
            stock0 = db.session.get(Product, 2).stock
        self.c.post("/cart/add/2", data={"quantity": 2})
        with mock.patch("aba_payway.create_purchase", return_value=_fake_purchase("MSFULL001")), \
                mock.patch("telegram_service.requests.post") as post:
            r = self.c.post("/checkout", data=FORM)
        self.assertEqual(r.status_code, 302)
        self.assertIn("/pay/aba/", r.headers["Location"])
        post.assert_not_called()  # waits for ABA PayWay confirmation
        oid = int(r.headers["Location"].rsplit("/", 1)[1])
        # Approve via ABA PayWay status check
        approved = {"ok": True, "paid": True, "status": "paid", "status_code": 0,
                    "payway_status": "APPROVED", "apv": "APV777", "amount": 199.0}
        with mock.patch("aba_payway.check_transaction", return_value=approved), \
                mock.patch("telegram_service.requests.post") as post:
            post.return_value.ok = True
            st = self.c.get(f"/api/payway/status/{oid}").get_json()
        self.assertTrue(st["paid"])
        # Telegram call
        post.assert_called_once()
        url = post.call_args[0][0]
        payload = post.call_args[1]["json"]
        self.assertIn("botTOK/sendMessage", url)
        self.assertEqual(payload["chat_id"], "42")
        self.assertIn("Jane", payload["text"])
        self.assertIn("Mechanical Keyboard × 2", payload["text"])
        self.assertIn("$199.00", payload["text"])
        # DB + confirmation
        html = self.c.get(st["redirect"]).get_data(as_text=True)
        self.assertIn("$199.00", html)
        self.assertIn("#%d" % oid, html)
        with app.app_context():
            o = db.session.get(Order, oid)
            self.assertEqual((o.customer_name, o.email, o.total), ("Jane", "jane@example.com", 199.0))
            self.assertEqual((o.payment_method, o.payment_status, o.payment_apv),
                             ("aba_payway", "paid", "APV777"))
            self.assertEqual(len(o.items), 1)
            self.assertEqual(db.session.get(Product, 2).stock, stock0 - 2)
        # cart cleared; receipt private to other sessions
        self.assertIn("Your cart is empty", self.c.get("/cart").get_data(as_text=True))
        self.assertEqual(app.test_client().get(st["redirect"]).status_code, 404)

    def test_telegram_failure_does_not_break_order(self):
        import requests
        self.c.post("/cart/add/4", data={"quantity": 1})
        oid, _ = self.checkout_aba(approve=False)
        approved = {"ok": True, "paid": True, "status": "paid", "status_code": 0,
                    "payway_status": "APPROVED", "apv": "APV888", "amount": 14.25}
        with mock.patch("aba_payway.check_transaction", return_value=approved), \
                mock.patch("telegram_service.requests.post", side_effect=requests.ConnectionError):
            resp = self.c.get(f"/api/payway/status/{oid}")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.get_json()["paid"])
        self.assertEqual(db.session.get(Order, oid).payment_status, "paid")

    # ---- admin ----
    def test_admin_requires_login(self):
        for path in ("/admin", "/admin/products/new", "/admin/products/1/edit"):
            self.assertEqual(self.c.get(path).status_code, 302, path)
        self.assertEqual(self.c.post("/admin/products/1/delete").status_code, 302)
        self.c.post("/admin/login", data={"username": "boss", "password": "wrong"})
        self.assertEqual(self.c.get("/admin").status_code, 302)
        self.c.post("/admin/login", data={"username": "nobody", "password": "pw"})
        self.assertEqual(self.c.get("/admin").status_code, 302)
        # passwords are stored hashed, and seeding twice doesn't duplicate the admin
        from models import AdminUser
        from seed import seed_admin
        seed_admin()
        u = AdminUser.query.one()
        self.assertNotEqual(u.password_hash, "pw")
        self.assertTrue(u.check_password("pw"))

    def test_admin_crud_and_orders_list(self):
        self.admin()
        html = self.c.get("/admin").get_data(as_text=True)
        self.assertIn("Recent Orders", html)
        r = self.c.post("/admin/products/new", data={
            "name": "Test Widget", "description": "d", "price": "9.5", "stock": "3", "image_url": ""})
        self.assertEqual(r.status_code, 302)
        p = Product.query.filter_by(name="Test Widget").one()
        self.c.post(f"/admin/products/{p.id}/edit", data={
            "name": "Widget Pro", "description": "d", "price": "12", "stock": "5", "image_url": ""})
        db.session.refresh(p)
        self.assertEqual((p.name, p.price, p.stock), ("Widget Pro", 12.0, 5))
        # invalid input rejected
        self.c.post("/admin/products/new", data={"name": "", "price": "-1", "stock": "x"})
        self.assertEqual(Product.query.filter_by(name="").count(), 0)
        # deleting a product that was ordered keeps the order intact
        self.c.post(f"/cart/add/{p.id}", data={"quantity": 1})
        self.checkout_aba()
        self.c.post(f"/admin/products/{p.id}/delete")
        self.assertIsNone(db.session.get(Product, p.id))
        self.assertIn("Widget Pro", self.c.get("/admin").get_data(as_text=True))
    # ---- repo-spec additions ----
    def test_share_buttons(self):
        html = self.c.get("/product/1").get_data(as_text=True)
        self.assertIn("facebook.com/sharer", html)
        self.assertIn("t.me/share/url", html)

    def test_inactive_hidden_from_store_but_listed_in_admin(self):
        self.admin()
        self.c.post("/admin/products/new", data={
            "name": "Hidden Thing", "price": "1", "stock": "5", "status": "inactive"})
        p = Product.query.filter_by(name="Hidden Thing").one()
        self.assertFalse(p.is_active)
        guest = app.test_client()
        self.assertNotIn("Hidden Thing", guest.get("/").get_data(as_text=True))
        self.assertEqual(guest.get(f"/product/{p.id}").status_code, 404)
        self.assertEqual(guest.post(f"/cart/add/{p.id}", data={"quantity": 1}).status_code, 404)
        dash = self.c.get("/admin").get_data(as_text=True)
        self.assertIn("Hidden Thing", dash)
        self.assertIn("Inactive", dash)

    def test_image_upload_and_replace(self):
        import io
        self.admin()
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 20
        self.c.post("/admin/products/new", data={
            "name": "Pic", "price": "2", "stock": "1", "status": "active",
            "image": (io.BytesIO(png), "x.png")}, content_type="multipart/form-data")
        p = Product.query.filter_by(name="Pic").one()
        self.assertTrue(p.image_url.startswith("/static/uploads/"))
        path = os.path.join(app.static_folder, "uploads", os.path.basename(p.image_url))
        self.assertTrue(os.path.isfile(path))
        self.assertEqual(self.c.get(p.image_url).status_code, 200)
        # bad extension rejected
        r = self.c.post("/admin/products/new", data={
            "name": "Evil", "price": "2", "stock": "1",
            "image": (io.BytesIO(b"x"), "evil.exe")}, content_type="multipart/form-data")
        self.assertEqual(Product.query.filter_by(name="Evil").count(), 0)
        # delete removes file
        self.c.post(f"/admin/products/{p.id}/delete")
        self.assertFalse(os.path.isfile(path))

    def test_admin_order_details(self):
        self.c.post("/cart/add/4", data={"quantity": 2})
        oid, _ = self.checkout_aba()
        self.assertEqual(self.c.get(f"/admin/orders/{oid}").status_code, 302)  # needs login
        self.admin()
        html = self.c.get(f"/admin/orders/{oid}").get_data(as_text=True)
        for s in ("Jane", "0123456789", "1 Main St", "Ceramic Coffee Mug", "$28.50"):
            self.assertIn(s, html)
        self.assertIn("View Details", self.c.get("/admin").get_data(as_text=True))
    # ---- customer accounts ----
    def test_customer_register_login_logout_and_orders(self):
        reg = {"name": "Sam", "email": "Sam@Example.com", "password": "secret1", "confirm": "secret1"}
        c = app.test_client()
        self.assertEqual(c.get("/account").status_code, 302)  # needs login
        # validation
        c.post("/register", data=dict(reg, confirm="nope"))
        c.post("/register", data=dict(reg, password="123", confirm="123"))
        from models import Customer
        self.assertEqual(Customer.query.count(), 0)
        # register logs in, email lowercased, password hashed
        r = c.post("/register", data=reg)
        self.assertEqual(r.status_code, 302)
        cu = Customer.query.one()
        self.assertEqual(cu.email, "sam@example.com")
        self.assertNotEqual(cu.password_hash, "secret1")
        html = c.get("/").get_data(as_text=True)
        self.assertIn("Sam", html)
        self.assertNotIn(">Register<", html)
        # duplicate email rejected
        c2 = app.test_client()
        c2.post("/register", data=reg)
        self.assertEqual(Customer.query.count(), 1)
        # checkout is prefilled and the order is linked to the customer
        c.post("/cart/add/4", data={"quantity": 1})
        self.assertIn("sam@example.com", c.get("/checkout").get_data(as_text=True))
        oid, _ = self.checkout_aba(client=c, data=dict(FORM, email="sam@example.com"))
        self.assertEqual(db.session.get(Order, oid).customer_id, cu.id)
        self.assertIn("#%d" % oid, c.get("/account").get_data(as_text=True))
        # logout
        self.assertEqual(c.post("/logout").status_code, 302)
        self.assertEqual(c.get("/account").status_code, 302)
        self.assertEqual(c.get(f"/confirmation/{oid}").status_code, 404)
        # login: wrong password, then right one; owner can reopen the receipt
        c.post("/login", data={"email": "sam@example.com", "password": "bad"})
        self.assertEqual(c.get("/account").status_code, 302)
        c.post("/login", data={"email": "SAM@example.com", "password": "secret1"})
        self.assertEqual(c.get("/account").status_code, 200)
        self.assertEqual(c.get(f"/confirmation/{oid}").status_code, 200)
        # another customer cannot see it
        d = app.test_client()
        d.post("/register", data=dict(reg, email="other@example.com"))
        self.assertEqual(d.get(f"/confirmation/{oid}").status_code, 404)

    def test_login_keeps_cart_and_blocks_open_redirect(self):
        from models import Customer
        cu = Customer(name="Kim", email="kim@example.com")
        cu.set_password("secret1")
        db.session.add(cu)
        db.session.commit()
        c = app.test_client()
        c.post("/cart/add/4", data={"quantity": 2})
        r = c.post("/login", data={"email": "kim@example.com", "password": "secret1",
                                   "next": "//evil.com"})
        self.assertEqual(r.headers["Location"], "/")
        self.assertIn(">2</span>", c.get("/cart").get_data(as_text=True))  # cart survived
        c.post("/logout")
        r = c.post("/login", data={"email": "kim@example.com", "password": "secret1",
                                   "next": "/cart"})
        self.assertEqual(r.headers["Location"], "/cart")
    # ---- ABA PayWay API ----
    def test_checkout_page_uses_aba_payway_only(self):
        self.c.post("/cart/add/4", data={"quantity": 1})
        html = self.c.get("/checkout").get_data(as_text=True)
        self.assertIn("ABA PayWay", html)
        self.assertIn("ABA KHQR", html)
        self.assertIn("ABA Mobile App", html)
        self.assertIn("Pay $14.25 with ABA PayWay", html)
        self.assertNotIn("card_number", html)
        self.assertNotIn("khqr_paid", html)
        self.assertEqual(self.c.get("/khqr.svg").status_code, 404)

    def test_inline_checkout_qr_and_paid_submit(self):
        self.c.post("/cart/add/4", data={"quantity": 1})
        with mock.patch("aba_payway.create_purchase", return_value=_fake_purchase("MSINLINE01")) as cp:
            r1 = self.c.post("/api/payway/checkout-qr", json={"payment_option": "abapay_khqr"})
            # Second call with same cart total & option reuses cached QR without calling ABA again
            r2 = self.c.post("/api/payway/checkout-qr", json={"payment_option": "abapay_khqr"})
        cp.assert_called_once()
        d1 = r1.get_json()
        self.assertTrue(d1["ok"])
        self.assertEqual(d1["tran_id"], "MSINLINE01")
        self.assertEqual(d1["tran_id"], r2.get_json()["tran_id"])
        self.assertTrue(d1["qr_image"].startswith("data:image/png;base64,"))

        # Check live status endpoint for the checkout QR tran_id
        with mock.patch("aba_payway.check_transaction", return_value={
            "ok": True, "paid": False, "status": "pending", "payway_status": "PENDING", "apv": "", "amount": 14.25
        }):
            chk = self.c.get("/api/payway/check-tran/MSINLINE01").get_json()
        self.assertFalse(chk["paid"])

        # Once paid on ABA PayWay, submitting /checkout with payway_tran_id confirms order immediately
        approved = {"ok": True, "paid": True, "status": "paid", "status_code": 0,
                    "payway_status": "APPROVED", "apv": "APVINLINE", "amount": 14.25}
        with mock.patch("aba_payway.check_transaction", return_value=approved), \
                mock.patch("telegram_service.requests.post") as tg:
            tg.return_value.ok = True
            resp = self.c.post("/checkout", data=dict(FORM, payway_tran_id="MSINLINE01",
                                                      payment_option="abapay_khqr"))
        self.assertEqual(resp.status_code, 302)
        self.assertIn("/confirmation/", resp.headers["Location"])
        oid = int(resp.headers["Location"].rsplit("/", 1)[1])
        o = db.session.get(Order, oid)
        self.assertEqual((o.payment_status, o.payment_ref, o.payment_apv), ("paid", "MSINLINE01", "APVINLINE"))
        tg.assert_called_once()

    def test_aba_payway_hash_and_payload_builder(self):
        import base64
        import hashlib
        import hmac
        import json
        import aba_payway

        payload = aba_payway.build_purchase_payload(
            tran_id="MS1T123456ABCDEF",
            amount=19.5,
            customer_name="Dara Chan",
            email="dara@example.com",
            phone="012345678",
            items=[{"name": "Mug", "quantity": 2, "price": 9.75}],
            payment_option="abapay_khqr",
            return_url="https://shop.example/api/payway/callback",
            continue_success_url="https://shop.example/pay/aba/1/return",
            req_time="20261208120000",
        )
        self.assertEqual(payload["merchant_id"], "ec_test")
        self.assertEqual(payload["amount"], "19.50")
        self.assertEqual(payload["firstname"], "Dara")
        self.assertEqual(payload["lastname"], "Chan")
        self.assertNotIn("shipping", payload)  # empty optional fields must be omitted
        decoded_items = json.loads(base64.b64decode(payload["items"]).decode())
        self.assertEqual(decoded_items, [{"name": "Mug", "quantity": 2, "price": 9.75}])
        self.assertEqual(
            base64.b64decode(payload["return_url"]).decode(),
            "https://shop.example/api/payway/callback",
        )
        # Independently verify HMAC-SHA512 hash
        b4 = "".join(str(payload.get(k, "")) for k in aba_payway.PURCHASE_HASH_ORDER)
        expected = base64.b64encode(
            hmac.new(b"test_secret_key", b4.encode(), hashlib.sha512).digest()
        ).decode()
        self.assertEqual(payload["hash"], expected)

    def test_aba_payway_checkout_poll_and_confirm(self):
        stock0 = db.session.get(Product, 4).stock
        self.c.post("/cart/add/4", data={"quantity": 2})
        checkout_html = self.c.get("/checkout").get_data(as_text=True)
        self.assertIn("ABA PayWay", checkout_html)

        aba_form = {k: v for k, v in FORM.items() if k != "khqr_paid"}
        aba_form["payment_method"] = "aba_payway"

        fake_purchase = {
            "ok": True,
            "mode": "qr",
            "tran_id": "MS99T000001ABCDEF",
            "qr_image": "data:image/png;base64,iVBORw0KGgo=",
            "qr_string": "000201010212...",
            "abapay_deeplink": "abamobilebank://ababank.com?type=payway&qrcode=test",
        }
        with mock.patch("aba_payway.create_purchase", return_value=fake_purchase) as cp, \
                mock.patch("telegram_service.requests.post") as tg:
            r = self.c.post("/checkout", data=aba_form)
        self.assertEqual(r.status_code, 302)
        cp.assert_called_once()
        tg.assert_not_called()  # Telegram alert waits until payment is actually approved
        loc = r.headers["Location"]
        self.assertIn("/pay/aba/", loc)
        oid = int(loc.rsplit("/", 1)[1])

        # Order is pending and stock is reserved
        o = db.session.get(Order, oid)
        self.assertEqual((o.payment_method, o.payment_status, o.payment_ref),
                         ("aba_payway", "pending", "MS99T000001ABCDEF"))
        self.assertEqual(db.session.get(Product, 4).stock, stock0 - 2)

        # Payment page renders official QR image & deeplink
        pay_html = self.c.get(loc).get_data(as_text=True)
        self.assertIn("data:image/png;base64,iVBORw0KGgo=", pay_html)
        self.assertIn("abamobilebank://ababank.com", pay_html)
        self.assertIn("MS99T000001ABCDEF", pay_html)

        # Poll while still pending -> remains pending
        pending_check = {"ok": True, "paid": False, "status": "pending",
                         "status_code": 2, "payway_status": "PENDING", "apv": "", "amount": 28.5}
        with mock.patch("aba_payway.check_transaction", return_value=pending_check):
            st = self.c.get(f"/api/payway/status/{oid}").get_json()
        self.assertFalse(st["paid"])
        self.assertEqual(st["status"], "pending")

        # Poll once approved -> marks paid, saves APV, sends Telegram once
        approved_check = {"ok": True, "paid": True, "status": "paid",
                          "status_code": 0, "payway_status": "APPROVED", "apv": "APV123456",
                          "amount": 28.5}
        with mock.patch("aba_payway.check_transaction", return_value=approved_check), \
                mock.patch("telegram_service.requests.post") as tg:
            tg.return_value.ok = True
            st = self.c.get(f"/api/payway/status/{oid}").get_json()
        self.assertTrue(st["paid"])
        self.assertEqual(st["apv"], "APV123456")
        self.assertEqual(st["redirect"], f"/confirmation/{oid}")
        tg.assert_called_once()
        self.assertIn("ABA PayWay (paid, ref MS99T000001ABCDEF, APV APV123456)",
                      tg.call_args[1]["json"]["text"])

        db.session.refresh(o)
        self.assertEqual((o.payment_status, o.payment_apv), ("paid", "APV123456"))
        receipt = self.c.get(f"/confirmation/{oid}").get_data(as_text=True)
        self.assertIn("ABA PayWay (KHQR)", receipt)
        self.assertIn("APV123456", receipt)

    def test_aba_payway_callback_verifies_and_is_idempotent(self):
        self.c.post("/cart/add/4", data={"quantity": 1})
        aba_form = {k: v for k, v in FORM.items() if k != "khqr_paid"}
        aba_form["payment_method"] = "aba_payway"
        fake_purchase = {
            "ok": True, "mode": "qr", "tran_id": "MSCB000001",
            "qr_image": "data:image/png;base64,AA==", "qr_string": "0002", "abapay_deeplink": "",
        }
        with mock.patch("aba_payway.create_purchase", return_value=fake_purchase):
            r = self.c.post("/checkout", data=aba_form)
        oid = int(r.headers["Location"].rsplit("/", 1)[1])

        # Spoofed callback when PayWay still reports PENDING must NOT mark paid
        with mock.patch("aba_payway.check_transaction", return_value={
            "ok": True, "paid": False, "status": "pending", "amount": 14.25, "apv": ""
        }), mock.patch("telegram_service.requests.post") as tg:
            resp = self.c.post("/api/payway/callback", json={"tran_id": "MSCB000001", "status": "0"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(db.session.get(Order, oid).payment_status, "pending")
        tg.assert_not_called()

        # Genuine callback verified via check-transaction-2 marks paid once
        with mock.patch("aba_payway.check_transaction", return_value={
            "ok": True, "paid": True, "status": "paid", "amount": 14.25, "apv": "APV999"
        }), mock.patch("telegram_service.requests.post") as tg:
            tg.return_value.ok = True
            r1 = self.c.post("/api/payway/callback", json={"tran_id": "MSCB000001", "apv": "APV999"})
            r2 = self.c.post("/api/payway/callback", json={"tran_id": "MSCB000001", "apv": "APV999"})
        self.assertEqual(r1.get_json()["payment_status"], "paid")
        self.assertEqual(r2.get_json()["payment_status"], "paid")
        tg.assert_called_once()  # duplicate callback doesn't re-notify

    def test_aba_payway_cancel_restores_stock_and_failure_leaves_cart(self):
        stock0 = db.session.get(Product, 4).stock
        self.c.post("/cart/add/4", data={"quantity": 2})
        aba_form = {k: v for k, v in FORM.items() if k != "khqr_paid"}
        aba_form["payment_method"] = "aba_payway"

        # API error on checkout does not create order or reduce stock
        n0 = Order.query.count()
        with mock.patch("aba_payway.create_purchase", return_value={"ok": False, "error": "Gateway down"}):
            r = self.c.post("/checkout", data=aba_form)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Order.query.count(), n0)
        self.assertEqual(db.session.get(Product, 4).stock, stock0)

        # Successful initiation followed by cancel restores stock
        with mock.patch("aba_payway.create_purchase", return_value={
            "ok": True, "mode": "qr", "tran_id": "MSCANCEL01",
            "qr_image": "data:image/png;base64,AA==", "qr_string": "0002", "abapay_deeplink": "",
        }):
            r = self.c.post("/checkout", data=aba_form)
        oid = int(r.headers["Location"].rsplit("/", 1)[1])
        self.assertEqual(db.session.get(Product, 4).stock, stock0 - 2)
        self.c.post(f"/pay/aba/{oid}/cancel")
        db.session.expire_all()
        self.assertEqual(db.session.get(Order, oid).payment_status, "cancelled")
        self.assertEqual(db.session.get(Product, 4).stock, stock0)

    def test_aba_payway_auto_retry_client_and_order_retry_endpoint(self):
        import requests
        import aba_payway

        # 1) check_transaction retries transient network error and succeeds on 2nd attempt
        ok_resp = mock.MagicMock()
        ok_resp.status_code = 200
        ok_resp.ok = True
        ok_resp.json.return_value = {
            "status": {"code": "00", "message": "Success!"},
            "data": {"payment_status_code": 2, "payment_status": "PENDING", "total_amount": 10},
        }
        with mock.patch("aba_payway.requests.post", side_effect=[requests.ConnectionError("net"), ok_resp]) as p, \
                mock.patch("aba_payway.time.sleep"):
            chk = aba_payway.check_transaction("MSRETRY01")
        self.assertEqual(p.call_count, 2)
        self.assertTrue(chk["ok"])
        self.assertEqual(chk["status"], "pending")
        self.assertTrue(chk["retryable"])

        # 2) ABA PayWay code 6 ("tran_id not found") is treated as retryable pending
        code6 = mock.MagicMock(status_code=200, ok=True)
        code6.json.return_value = {"status": {"code": 6, "message": "tran_id not found"}}
        with mock.patch("aba_payway.requests.post", return_value=code6):
            chk6 = aba_payway.check_transaction("MSRETRY02")
        self.assertTrue(chk6["ok"])
        self.assertEqual(chk6["status"], "pending")
        self.assertTrue(chk6["retryable"])

        # 3) /api/payway/retry/<order_id> regenerates a new transaction & re-reserves stock after failure
        stock0 = db.session.get(Product, 4).stock
        self.c.post("/cart/add/4", data={"quantity": 1})
        oid, _ = self.checkout_aba(tran_id="MSFAIL01", approve=False)
        self.assertEqual(db.session.get(Product, 4).stock, stock0 - 1)

        # Simulate ABA PayWay declining the first attempt -> marks failed & restores stock
        with mock.patch("aba_payway.check_transaction", return_value={
            "ok": True, "paid": False, "retryable": False, "status": "failed", "payway_status": "DECLINED"
        }):
            st = self.c.get(f"/api/payway/status/{oid}").get_json()
        self.assertEqual(st["status"], "failed")
        self.assertEqual(db.session.get(Product, 4).stock, stock0)

        # Retry endpoint issues a brand-new tran_id + QR and re-reserves stock
        with mock.patch("aba_payway.create_purchase", return_value=_fake_purchase("MSNEWQR02")):
            rt = self.c.post(f"/api/payway/retry/{oid}").get_json()
        self.assertTrue(rt["ok"])
        self.assertEqual(rt["tran_id"], "MSNEWQR02")
        db.session.expire_all()
        o = db.session.get(Order, oid)
        self.assertEqual((o.payment_status, o.payment_ref), ("pending", "MSNEWQR02"))
        self.assertEqual(db.session.get(Product, 4).stock, stock0 - 1)
        self.assertEqual(len(o.transactions), 2)

    def test_generate_qr_19_field_hash_and_admin_sync(self):
        import base64
        import hashlib
        import hmac
        import aba_payway

        payload = aba_payway.build_generate_qr_payload(
            tran_id="GQR00001",
            amount=25.5,
            customer_name="Sok Dara",
            email="sok@example.com",
            phone="012345678",
            items=[{"name": "Keyboard", "quantity": 1, "price": 25.5}],
            callback_url="https://shop.example/api/payway/callback",
            return_params="order-7",
            lifetime=15,
            qr_image_template="template3_color",
            req_time="20261208120000",
        )
        self.assertEqual(payload["lifetime"], 15)
        self.assertEqual(payload["qr_image_template"], "template3_color")
        self.assertEqual(payload["first_name"], "Sok")
        self.assertEqual(payload["last_name"], "Dara")
        b4 = "".join(str(payload.get(k, "")) for k in aba_payway.GENERATE_QR_HASH_ORDER)
        expected = base64.b64encode(
            hmac.new(b"test_secret_key", b4.encode(), hashlib.sha512).digest()
        ).decode()
        self.assertEqual(payload["hash"], expected)

        # Admin sync reconciles a pending order directly with ABA PayWay
        self.c.post("/cart/add/4", data={"quantity": 1})
        oid, _ = self.checkout_aba(tran_id="MSADMIN01", approve=False)
        self.admin()
        approved = {"ok": True, "paid": True, "status": "paid", "status_code": 0,
                    "payway_status": "APPROVED", "apv": "APVADM", "bank_ref": "BK999",
                    "payer_account": "*456", "amount": 14.25}
        with mock.patch("aba_payway.check_transaction", return_value=approved), \
                mock.patch("telegram_service.requests.post") as tg:
            tg.return_value.ok = True
            r = self.c.post(f"/admin/orders/{oid}/sync-payway")
        self.assertEqual(r.status_code, 302)
        tg.assert_called_once()
        detail_html = self.c.get(f"/admin/orders/{oid}").get_data(as_text=True)
        self.assertIn("MSADMIN01", detail_html)
        self.assertIn("APVADM", detail_html)
        self.assertIn("BK999", detail_html)

    def test_aba_payway_popup_checkout_mode(self):
        with mock.patch.dict(os.environ, {"PAYWAY_CHECKOUT_MODE": "popup"}):
            self.c.post("/cart/add/4", data={"quantity": 2})
            html = self.c.get("/checkout").get_data(as_text=True)
            self.assertIn("checkout2-0.js", html)
            self.assertIn("aba_merchant_request", html)
            self.assertIn("AbaPayway.checkout()", html)
            self.assertIn("Visa / Mastercard", html)
            self.assertIn("ABA KHQR", html)

            # Prepare checkout creates pending order & returns signed hidden form fields
            r = self.c.post("/api/payway/prepare-checkout", json=dict(FORM, payment_option=""))
            self.assertEqual(r.status_code, 200)
            d = r.get_json()
            self.assertTrue(d["ok"])
            self.assertEqual(d["amount"], 28.5)
            self.assertIn("hash", d["fields"])
            self.assertEqual(d["fields"]["merchant_id"], "ec_test")
            self.assertEqual(d["fields"]["amount"], "28.50")
            self.assertEqual(d["fields"]["tran_id"], d["tran_id"])
            self.assertEqual(d["fields"]["payment_gate"], "0")
            oid = d["order_id"]

            # Reopening popup with order_id creates a fresh tran_id on the SAME order (no duplicate order)
            n_orders = Order.query.count()
            r2 = self.c.post("/api/payway/prepare-checkout", json={"order_id": oid, "payment_option": "cards"})
            d2 = r2.get_json()
            self.assertTrue(d2["ok"])
            self.assertEqual(d2["order_id"], oid)
            self.assertEqual(d2["fields"]["payment_option"], "cards")
            self.assertEqual(Order.query.count(), n_orders)

            # Dedicated /pay/aba/<oid> page renders checkout2-0.js popup form
            pay_html = self.c.get(f"/pay/aba/{oid}").get_data(as_text=True)
            self.assertIn("checkout2-0.js", pay_html)
            self.assertIn("aba_merchant_request", pay_html)

    def test_healthz_and_render_proxy_https_callbacks(self):
        import base64

        r = self.c.get("/healthz")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["status"], "ok")

        # Behind Render's HTTPS reverse proxy, callback & return URLs must resolve to https://
        with mock.patch.dict(os.environ, {"PAYWAY_CHECKOUT_MODE": "popup", "PAYWAY_PUBLIC_URL": ""}):
            self.c.post("/cart/add/4", data={"quantity": 1})
            prep = self.c.post(
                "/api/payway/prepare-checkout",
                json=dict(FORM, payment_option=""),
                headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "minishop.onrender.com"},
            )
        self.assertEqual(prep.status_code, 200)
        fields = prep.get_json()["fields"]
        decoded_cb = base64.b64decode(fields["return_url"]).decode()
        self.assertEqual(decoded_cb, "https://minishop.onrender.com/api/payway/callback")
        self.assertTrue(fields["continue_success_url"].startswith("https://minishop.onrender.com/pay/aba/"))


if __name__ == "__main__":
    unittest.main()
