from django.urls import path

from dictionary import google_auth

# Username/password accounts are retired (2026-12-02): logging in is Sign in with Google, and the server keeps no
# user data (dictionary/google_auth.py). The old views stay in views.py for now, unrouted.
urlpatterns = [
    path("login/", google_auth.login_page, name="login"),
    path("signup/", google_auth.login_page, name="signup"),
]

# Retired username/password accounts, kept for turning back on (replace the list above with this one, and
# re-enable "api/account/" in yabai_site/urls.py, the account sync in app.js and index.html, and
# tests/test_accounts_password.py):
#
# from django.contrib.auth.views import LogoutView
# from . import views
#
# urlpatterns = [
#     path("login/", views.ThrottledLoginView.as_view(), name="login"),
#     path("logout/", LogoutView.as_view(), name="logout"),  # POST only
#     path("signup/", views.signup, name="signup"),
# ]
