SMARTMART CONTROL - MULTI-USER SHARED-SHOP EDITION
==================================================

WHAT CHANGED
- Real accounts (Django sessions, hashed passwords, CSRF protection, login throttling).
- Shops: register to create a shop (you become Admin) or join a shop with its 8-letter shop code.
- Roles: Admin, Manager, Staff (permission table below).
- One central Django database. Products, stock, bills, sales, reports, alerts, footfall and
  settings are shared by everyone in the same shop. Browser storage is no longer the database.
- Live sync: every open browser asks the server every 3 seconds "what changed?" and updates itself.
- Products page: "Scan Barcode" (camera), USB scanner and manual entry. Unknown barcode -> "Add this product".
- Billing is checked and saved on the server in one transaction, so two counters can never sell the same last unit.

RUN ON WINDOWS (VS CODE TERMINAL, POWERSHELL)
  cd smartmart-control\backend
  py -m venv .venv
  .venv\Scripts\Activate.ps1          (if blocked: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned)
  pip install -r requirements.txt
  python manage.py migrate
  python manage.py runserver
Open http://localhost:8000 (Chrome or Edge). Do NOT open index.html by double-click.
Optional Django admin site: python manage.py createsuperuser, then http://localhost:8000/admin/
Run the tests: python manage.py test

USE FROM OTHER DEVICES
  python manage.py runserver 0.0.0.0:8000     then open http://YOUR-PC-IP:8000 on the phone/laptop.
  Phone cameras only work on HTTPS (or localhost). For camera scanning on a phone use an HTTPS address
  (e.g. a tunnel such as Cloudflare Tunnel or ngrok) and set:
     $env:SMARTMART_TRUSTED_ORIGINS="https://your-address.example"
  USB scanners and manual entry work over plain http.

FIRST USE
1. Register -> "Create a new shop". You are the Admin. Team page shows the shop code.
2. Colleagues Register -> "Join a shop with a code". They start as Staff; Admin changes roles on the Team page.
3. Old data in this browser (from the previous version) is offered for import to an empty shop.
   If an old backend database existed, the first Admin to register adopts its data.

ROLES
                                   Staff   Manager   Admin
  Products: view, add, receive      yes      yes       yes
  Billing, Bills, CSV import        yes      yes       yes
  Edit / delete product             -        yes       yes
  Write off stock, return a bill    -        yes       yes
  Dashboard, Alerts, Footfall,
  Reports, Stock AI, PDF/Excel      -        yes       yes
  Alert rules, queue                -        yes       yes
  Add / remove Staff                -        yes       yes
  Change roles, add Managers/Admins,
  new shop code, demo/clear/import  -        -         yes

PRODUCTION NOTES
- Set SMARTMART_DEBUG=0 and SMARTMART_SECRET_KEY, SMARTMART_ALLOWED_HOSTS; serve over HTTPS.
- SQLite is fine for a few counters. For many simultaneous counters switch DATABASES in settings.py to PostgreSQL.
- Each browser loads the last 90 days of bills and 60 days of footfall (SMARTMART_STATE_BILL_DAYS / _FOOT_DAYS).
  Reports and PDF/Excel always read the full database.
- Not included yet: e-mail verification and "forgot password" (needs an e-mail server).
