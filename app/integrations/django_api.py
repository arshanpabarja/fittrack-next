import json
import ssl
import certifi
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from app.domain.errors import FitTrackError
from app.domain.models import CoachAccount, MembershipApplication, SignupPlan


class DjangoApiError(FitTrackError):
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


def _ca_bundle_path():
    bundled = Path(__file__).resolve().parents[2] / "certifi" / "cacert.pem"
    if bundled.is_file():
        return str(bundled)
    return certifi.where()


class DjangoApiClient:
    def __init__(self, base_url, token, timeout=6):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        # Pass the packaged CA bundle directly. In a standalone Windows build,
        # create_default_context() may otherwise try a Python installation path
        # that does not exist on the customer's computer before certifi can be
        # loaded.
        self.ssl_context = ssl.create_default_context(cafile=_ca_bundle_path())

    def _request(self, method, path, payload=None):
        body = None
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self.token}",
        }
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(
            f"{self.base_url}{path}",
            data=body,
            headers=headers,
            method=method,
        )
        try:
            with urlopen(request, timeout=self.timeout, context=self.ssl_context) as response:
                data = json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            try:
                data = json.loads(exc.read().decode("utf-8"))
                message = data.get("message") or str(exc)
            except Exception:
                message = str(exc)
            raise DjangoApiError(message, status_code=exc.code) from exc
        except (URLError, TimeoutError, OSError) as exc:
            reason = exc.reason if isinstance(exc, URLError) else exc
            if isinstance(reason, ssl.SSLCertVerificationError):
                raise DjangoApiError(
                    "گواهی امن سایت تأیید نشد؛ تاریخ و ساعت ویندوز و به‌روز بودن بسته certifi را بررسی کنید."
                ) from exc
            raise DjangoApiError(
                "ارتباط با سایت برقرار نشد؛ وضعیت Django و شبکه را بررسی کنید."
            ) from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DjangoApiError("پاسخ دریافتی از سایت معتبر نیست.") from exc
        if not data.get("ok"):
            raise DjangoApiError(data.get("message") or "درخواست سایت انجام نشد.")
        return data

    def telemetry(self, payload):
        return self._request("POST", "/api/desktop/telemetry", payload)

    def download_release(self, url, destination, expected_size):
        target = urlsplit(str(url))
        base = urlsplit(self.base_url)
        if (
            target.scheme != "https"
            or target.scheme != base.scheme
            or target.netloc != base.netloc
            or target.username
            or target.password
        ):
            raise DjangoApiError("آدرس دانلود نسخه جدید معتبر نیست.")
        request = Request(
            url,
            headers={
                "Accept": "application/zip",
                "Authorization": f"Bearer {self.token}",
            },
            method="GET",
        )
        destination = Path(destination)
        temporary = destination.with_suffix(destination.suffix + ".part")
        destination.parent.mkdir(parents=True, exist_ok=True)
        received = 0
        try:
            with urlopen(request, timeout=max(self.timeout, 30), context=self.ssl_context) as response:
                length = response.headers.get("Content-Length")
                if length and int(length) != int(expected_size):
                    raise DjangoApiError("اندازه فایل نسخه جدید با اطلاعات سرور یکسان نیست.")
                with temporary.open("wb") as stream:
                    while True:
                        chunk = response.read(1024 * 1024)
                        if not chunk:
                            break
                        received += len(chunk)
                        if received > int(expected_size):
                            raise DjangoApiError("حجم فایل نسخه جدید بیش از مقدار اعلام‌شده است.")
                        stream.write(chunk)
            if received != int(expected_size):
                raise DjangoApiError("دانلود نسخه جدید ناقص است.")
            temporary.replace(destination)
            return destination
        except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
            if isinstance(exc, DjangoApiError):
                raise
            raise DjangoApiError("دانلود نسخه جدید انجام نشد.") from exc
        finally:
            temporary.unlink(missing_ok=True)

    def list_pending(self, mobile=""):
        query = urlencode({"mobile": mobile.strip()}) if mobile.strip() else ""
        suffix = f"?{query}" if query else ""
        payload = self._request("GET", f"/api/desktop/applications{suffix}")
        return tuple(
            MembershipApplication(
                id=int(item["id"]),
                full_name=item.get("fullName", ""),
                first_name=item.get("firstName", ""),
                last_name=item.get("lastName", ""),
                mobile=item.get("mobile", ""),
                national_id=item.get("nationalId", ""),
                address=item.get("address", ""),
                plan=item.get("plan", ""),
                plan_id=int(item.get("planId") or 0),
                gender=item.get("gender", "all"),
                price=int(item.get("price") or 0),
                requested_at=item.get("requestedAt", ""),
                status=item.get("status", "pending"),
            )
            for item in payload.get("applications", [])
        )

    def activate(self, application_id, legacy_member_id, paid_amount):
        return self._request(
            "POST",
            f"/api/desktop/applications/{int(application_id)}/activate",
            {
                "legacyMemberId": int(legacy_member_id),
                "paidAmount": int(paid_amount),
            },
        )

    def list_plans(self):
        payload = self._request("GET", "/api/plans")
        return tuple(
            SignupPlan(
                id=int(item["id"]),
                name=item.get("name", ""),
                price=int(item.get("price") or 0),
                gender=item.get("gender", "all"),
                sessions_per_month=int(item.get("sessions_per_month") or 0),
            )
            for item in payload.get("plans", [])
        )

    @staticmethod
    def _plan(item):
        return SignupPlan(
            id=int(item["id"]),
            name=item.get("name", ""),
            price=int(item.get("price") or 0),
            gender=item.get("gender", "all"),
            sessions_per_month=int(item.get("sessionsPerMonth") or 0),
            is_active=bool(item.get("isActive", True)),
        )

    def list_admin_plans(self):
        payload = self._request("GET", "/api/desktop/plans")
        return tuple(self._plan(item) for item in payload.get("plans", []))

    def save_plan(self, values, plan_id=None):
        payload = {
            "name": values["name"],
            "price": int(values["price"]),
            "gender": values["gender"],
            "sessionsPerMonth": int(values["sessions_per_month"]),
            "isActive": bool(values.get("is_active", True)),
        }
        if plan_id is None:
            result = self._request("POST", "/api/desktop/plans", payload)
        else:
            result = self._request("PATCH", f"/api/desktop/plans/{int(plan_id)}", payload)
        return self._plan(result["plan"])

    @staticmethod
    def _coach(item):
        return CoachAccount(
            id=int(item["id"]),
            mobile=item.get("mobile", ""),
            full_name=item.get("fullName", ""),
            specialty=item.get("specialty", ""),
            plan_ids=tuple(int(value) for value in item.get("planIds", [])),
            plans=tuple(str(value) for value in item.get("plans", [])),
            profile_complete=bool(item.get("profileComplete")),
        )

    def list_coaches(self):
        payload = self._request("GET", "/api/desktop/coaches")
        return tuple(self._coach(item) for item in payload.get("coaches", []))

    def save_coach(self, *, mobile, password, plan_ids, coach_id=None):
        payload = {
            "mobile": str(mobile),
            "password": str(password),
            "planIds": [int(value) for value in plan_ids],
        }
        if coach_id is None:
            result = self._request("POST", "/api/desktop/coaches", payload)
        else:
            result = self._request(
                "PATCH",
                f"/api/desktop/coaches/{int(coach_id)}",
                payload,
            )
        return self._coach(result["coach"])

    def reset_member_password(self, legacy_member_id, password):
        return self._request(
            "PATCH",
            f"/api/desktop/members/{int(legacy_member_id)}/password",
            {"password": str(password)},
        )
