
import os
import json
import re
import hashlib
import hmac
import secrets
import base64
import traceback
import ydb
import ydb.iam


driver = ydb.Driver(
    endpoint=os.environ["YDB_ENDPOINT"],
    database=os.environ["YDB_DATABASE"],
    credentials=ydb.iam.MetadataUrlCredentials(),
)

driver.wait(fail_fast=True, timeout=5)

pool = ydb.QuerySessionPool(driver)


class APIError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def log_error(error, stage):
    print(
        f"VCM ERROR: stage={stage}, "
        f"type={type(error).__name__}",
        flush=True,
    )

    for frame in traceback.extract_tb(
        error.__traceback__
    ):
        print(
            f"VCM TRACE: {frame.filename}:"
            f"{frame.lineno} in {frame.name}",
            flush=True,
        )


def response(status, data):
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json",
            "Cache-Control": "no-store",
        },
        "body": json.dumps(
            data, ensure_ascii=False
        ),
    }


def digest(value):
    return hashlib.sha256(
        value.encode("utf-8")
    ).hexdigest()


def require_secret(data, env_name):
    expected = os.environ.get(env_name, "")
    supplied = data.get("api_key", "")

    if not expected:
        raise APIError(
            503, "authorization_not_configured"
        )

    if not isinstance(supplied, str) or not supplied:
        raise APIError(403, "access_denied")

    if not hmac.compare_digest(
        digest(supplied), digest(expected)
    ):
        raise APIError(403, "access_denied")




def require_admin(data):
    # Administrative actions use the existing Bot API key and a fixed Telegram ID.
    require_secret(data, "VCM_BOT_API_KEY")
    expected = os.environ.get("VCM_TELEGRAM_ADMIN_ID", "").strip()
    supplied = data.get("admin_telegram_id")
    if not expected.isdigit():
        raise APIError(503, "admin_authorization_not_configured")
    if type(supplied) is not int or not hmac.compare_digest(str(supplied), expected):
        raise APIError(403, "access_denied")


def utf8(value):
    return ydb.TypedValue(
        value=value,
        value_type=ydb.PrimitiveType.Utf8,
    )


def query(tx, sql, params=None, commit=False):
    with tx.execute(
        sql,
        params or {},
        commit_tx=commit,
    ) as result_sets:
        return list(result_sets)


def health(session):
    with session.transaction() as tx:
        for table in (
            "servers",
            "users",
            "server_access",
            "pairing_codes",
        ):
            query(
                tx,
                f"SELECT * FROM `{table}` LIMIT 0;"
            )

        tx.commit()

    return {
        "ok": True,
        "service": "vcm-registry-api",
        "database": "connected",
        "tables": "available",
        "api_version": "1.0",
    }


def field(data, name, maximum=128):
    value = data.get(name)

    if not isinstance(value, str):
        raise APIError(
            400, "invalid_" + name
        )

    value = value.strip()

    if not value or len(value) > maximum:
        raise APIError(
            400, "invalid_" + name
        )

    return value


def get_cid(data):
    cid = field(data, "cid")

    if not re.fullmatch(
        r"[A-Za-z0-9_-]{8,128}", cid
    ):
        raise APIError(400, "invalid_cid")

    return cid


def authenticate_server(tx, data):
    cid = get_cid(data)
    key = field(data, "server_key", 256)

    result = query(
        tx,
        """
        DECLARE $cid AS Utf8;

        SELECT auth_key_hash
        FROM `servers`
        WHERE cid = $cid;
        """,
        {
            "$cid": utf8(cid),
        },
    )

    rows = result[0].rows

    if not rows:
        raise APIError(403, "access_denied")

    expected = rows[0].auth_key_hash or ""

    if not hmac.compare_digest(
        digest(key), expected
    ):
        raise APIError(403, "access_denied")

    return cid


def register_server(session, data):
    print(
        "VCM REGISTER: authorization started",
        flush=True,
    )

    require_secret(
        data, "VCM_REGISTRATION_KEY"
    )

    print(
        "VCM REGISTER: authorization successful",
        flush=True,
    )

    cid = get_cid(data)
    name = field(data, "name")
    version = field(data, "version", 32)

    print(
        "VCM REGISTER: validation successful",
        flush=True,
    )

    key = secrets.token_urlsafe(32)

    with session.transaction() as tx:
        print(
            "VCM REGISTER: checking existing server",
            flush=True,
        )

        result = query(
            tx,
            """
            DECLARE $cid AS Utf8;

            SELECT cid
            FROM `servers`
            WHERE cid = $cid;
            """,
            {
                "$cid": utf8(cid),
            },
        )

        if result[0].rows:
            tx.rollback()

            raise APIError(
                409, "server_already_registered"
            )

        print(
            "VCM REGISTER: existing server check successful",
            flush=True,
        )

        print(
            "VCM REGISTER: inserting server",
            flush=True,
        )

        query(
            tx,
            """
            DECLARE $cid AS Utf8;
            DECLARE $name AS Utf8;
            DECLARE $version AS Utf8;
            DECLARE $key_hash AS Utf8;
            DECLARE $status AS Utf8;

            INSERT INTO `servers` (
                cid,
                name,
                version,
                auth_key_hash,
                created_at,
                updated_at,
                last_seen,
                status
            )
            VALUES (
                $cid,
                $name,
                $version,
                $key_hash,
                CurrentUtcTimestamp(),
                CurrentUtcTimestamp(),
                CurrentUtcTimestamp(),
                $status
            );
            """,
            {
                "$cid": utf8(cid),
                "$name": utf8(name),
                "$version": utf8(version),
                "$key_hash": utf8(digest(key)),
                "$status": utf8("registered"),
            },
            commit=True,
        )

    print(
        "VCM REGISTER: registration successful",
        flush=True,
    )

    return {
        "ok": True,
        "cid": cid,
        "server_key": key,
    }


def update_server(session, data):
    print(
        "VCM UPDATE: authorization started",
        flush=True,
    )

    with session.transaction() as tx:
        try:
            cid = authenticate_server(tx, data)

            name = field(data, "name")
            version = field(
                data, "version", 32
            )

        except APIError:
            tx.rollback()
            raise

        print(
            "VCM UPDATE: authorization successful",
            flush=True,
        )

        query(
            tx,
            """
            DECLARE $cid AS Utf8;
            DECLARE $name AS Utf8;
            DECLARE $version AS Utf8;

            UPDATE `servers`
            SET name = $name,
                version = $version,
                updated_at = CurrentUtcTimestamp(),
                last_seen = CurrentUtcTimestamp()
            WHERE cid = $cid;
            """,
            {
                "$cid": utf8(cid),
                "$name": utf8(name),
                "$version": utf8(version),
            },
            commit=True,
        )

    print(
        "VCM UPDATE: update successful",
        flush=True,
    )

    return {
        "ok": True,
        "cid": cid,
    }


def create_invitation(session, data):
    require_admin(data)
    name = field(data, 'display_name')
    invitation_id = secrets.token_hex(16)
    with session.transaction() as tx:
        cid = get_cid(data)
        code = None
        code_hash = None
        for _ in range(20):
            candidate = f"{secrets.randbelow(1_000_000):06d}"
            candidate_hash = digest(candidate)
            existing = query(tx, """
                DECLARE $hash AS Utf8;
                SELECT code_hash FROM `pairing_codes`
                WHERE code_hash = $hash AND status = "pending"u
                  AND expires_at > CurrentUtcTimestamp();
            """, {"$hash": utf8(candidate_hash)})[0].rows
            if not existing:
                code, code_hash = candidate, candidate_hash
                break
        if code is None:
            raise APIError(503, "invitation_code_generation_failed")
        query(tx, """
        DECLARE $cid AS Utf8;
        DECLARE $name AS Utf8;
        DECLARE $id AS Utf8;
        DECLARE $hash AS Utf8;
        INSERT INTO `pairing_codes` (code_hash, invitation_id, cid, display_name, created_at, expires_at, status)
        VALUES ($hash, $id, $cid, $name, CurrentUtcTimestamp(), CurrentUtcTimestamp() + Interval("PT24H"), "pending"u);
        """, {"$cid": utf8(cid), "$name": utf8(name), "$id": utf8(invitation_id), "$hash": utf8(code_hash)}, commit=True)
    return {"ok": True, "invitation_id": invitation_id, "code": code, "expires_in": 86400}


def telegram_id(data):
    value = data.get('telegram_id')
    if type(value) is not int or not 0 < value < 2**63:
        raise APIError(400, 'invalid_telegram_id')
    return ydb.TypedValue(value=value, value_type=ydb.PrimitiveType.Int64)


def redeem_invitation(session, data):
    require_secret(data, 'VCM_BOT_API_KEY')
    code = field(data, 'code', 6)
    if not re.fullmatch(r"[0-9]{6}", code):
        raise APIError(400, "invalid_code_format")
    expected_cid = get_cid(data) if data.get("cid") else None
    uid = telegram_id(data)
    username = data.get('telegram_username') or ''
    if not isinstance(username, str) or len(username) > 128:
        raise APIError(400, 'invalid_telegram_username')
    with session.transaction() as tx:
        rows = query(tx, '''DECLARE $hash AS Utf8;
        SELECT cid, invitation_id, display_name FROM `pairing_codes`
        WHERE code_hash = $hash AND status = "pending"u AND expires_at > CurrentUtcTimestamp();
        ''', {'$hash': utf8(digest(code))})[0].rows
        if not rows:
            raise APIError(403, 'invalid_or_expired_code')
        row = rows[0]
        if expected_cid and not hmac.compare_digest(str(row.cid), expected_cid):
            tx.rollback()
            raise APIError(403, "invitation_cid_mismatch")
        params = {'$hash': utf8(digest(code)), '$uid': uid, '$username': utf8(username), '$cid': utf8(row.cid), '$id': utf8(row.invitation_id), '$name': utf8(row.display_name)}
        query(tx, '''
        DECLARE $hash AS Utf8;
        DECLARE $uid AS Int64;
        DECLARE $username AS Utf8;
        DECLARE $cid AS Utf8;
        DECLARE $id AS Utf8;
        DECLARE $name AS Utf8;
        $existing = SELECT created_at FROM `users` WHERE telegram_id = $uid;
        UPSERT INTO `users` (telegram_id, telegram_username, created_at)
        VALUES ($uid, $username, COALESCE((SELECT created_at FROM $existing), CurrentUtcTimestamp()));
        UPSERT INTO `server_access` (cid, telegram_id, display_name, invitation_id, created_at, revoked_at)
        VALUES ($cid, $uid, $name, $id, CurrentUtcTimestamp(), NULL);
        UPDATE `pairing_codes` SET status = "used"u, used_at = CurrentUtcTimestamp(), telegram_id = $uid WHERE code_hash = $hash;
        ''', params, commit=True)
    return {'ok': True, 'cid': row.cid}


def list_servers(session, data):
    require_secret(data, 'VCM_BOT_API_KEY')
    with session.transaction() as tx:
        rows = query(tx, '''DECLARE $uid AS Int64;
        SELECT s.cid AS cid, s.name AS name, s.version AS version,
               s.status AS status, s.last_seen AS last_seen
        FROM `server_access` AS a INNER JOIN `servers` AS s ON a.cid = s.cid
        WHERE a.telegram_id = $uid AND a.revoked_at IS NULL;
        ''', {'$uid': telegram_id(data)}, commit=True)[0].rows
    return {'ok': True, 'servers': [
        {'cid': r.cid, 'name': r.name, 'version': r.version,
         'status': r.status, 'last_seen': str(r.last_seen)}
        for r in rows
    ]}


def revoke_own_access(session, data):
    require_secret(data, "VCM_BOT_API_KEY")
    uid = telegram_id(data)
    cid = get_cid(data)
    with session.transaction() as tx:
        query(tx, """
        DECLARE $cid AS Utf8;
        DECLARE $uid AS Int64;
        UPDATE `server_access`
        SET revoked_at = CurrentUtcTimestamp()
        WHERE cid = $cid AND telegram_id = $uid AND revoked_at IS NULL;
        """, {"$cid": utf8(cid), "$uid": uid}, commit=True)
    return {"ok": True, "cid": cid}


def revoke_access(session, data):
    require_admin(data)
    uid = telegram_id(data)
    with session.transaction() as tx:
        cid = get_cid(data)
        query(tx, '''DECLARE $cid AS Utf8; DECLARE $uid AS Int64;
        UPDATE `server_access` SET revoked_at = CurrentUtcTimestamp()
        WHERE cid = $cid AND telegram_id = $uid AND revoked_at IS NULL;
        ''', {'$cid': utf8(cid), '$uid': uid}, commit=True)
    return {'ok': True}


def parse_request(event):
    if not isinstance(event, dict):
        raise APIError(
            400, "invalid_request"
        )

    method = str(
        event.get("httpMethod") or ""
    ).upper()

    path = event.get("path") or ""

    if not isinstance(path, str):
        raise APIError(400, "invalid_path")

    path = path.rstrip("/") or "/"

    if "body" in event:
        body = event["body"] or "{}"

        if event.get("isBase64Encoded"):
            body = base64.b64decode(
                body, validate=True
            ).decode("utf-8")

        if isinstance(body, str):
            data = json.loads(body)

        elif isinstance(body, dict):
            data = body.copy()

        else:
            raise APIError(
                400, "invalid_request"
            )

    else:
        data = event.copy()

    if not isinstance(data, dict):
        raise APIError(
            400, "invalid_request"
        )

    headers = event.get("headers") or {}

    if not isinstance(headers, dict):
        raise APIError(
            400, "invalid_headers"
        )

    headers = {
        str(key).lower(): value
        for key, value in headers.items()
    }

    if "x-api-key" in headers:
        data["api_key"] = headers[
            "x-api-key"
        ]

    if "x-server-key" in headers:
        data["server_key"] = headers[
            "x-server-key"
        ]

    routes = {
        "/invitations/create": ("POST", "create_invitation"),
        "/invitations/redeem": ("POST", "redeem_invitation"),
        "/servers/list": ("POST", "list_servers"),
        "/access/revoke": ("POST", "revoke_access"),
        "/access/remove": ("POST", "revoke_own_access"),
        "/health": (
            "GET", "health"
        ),
        "/register": (
            "POST", "register_server"
        ),
        "/update": (
            "POST", "update_server"
        ),
    }

    if method and path in routes:
        expected_method, action = routes[path]

        if method != expected_method:
            raise APIError(
                405, "method_not_allowed"
            )

        if (
            "action" in data
            and data["action"] != action
        ):
            raise APIError(
                400, "action_mismatch"
            )

    elif method and path != "/":
        raise APIError(404, "not_found")

    else:
        if method and method != "POST":
            raise APIError(
                405, "method_not_allowed"
            )

        action = data.get("action")

        if not action:
            raise APIError(
                400, "action_required"
            )

    if not isinstance(action, str):
        raise APIError(
            400, "invalid_action"
        )

    return action, data


def handler(event, context):
    stage = "parse_request"

    try:
        action, data = parse_request(event)

        if action == "health":
            stage = "health"

            result = pool.retry_operation_sync(
                health
            )

        elif action == "register_server":
            stage = "register_server"

            require_secret(
                data, "VCM_REGISTRATION_KEY"
            )

            result = pool.retry_operation_sync(
                lambda session: register_server(
                    session, data
                )
            )

        elif action == "update_server":
            stage = "update_server"

            result = pool.retry_operation_sync(
                lambda session: update_server(
                    session, data
                )
            )

        elif action in ("create_invitation", "redeem_invitation", "list_servers", "revoke_access", "revoke_own_access"):
            stage = action
            operation = {"create_invitation": create_invitation, "redeem_invitation": redeem_invitation, "list_servers": list_servers, "revoke_access": revoke_access, "revoke_own_access": revoke_own_access}[action]
            result = pool.retry_operation_sync(lambda session: operation(session, data))

        else:
            raise APIError(
                400, "unknown_action"
            )

        return response(200, result)

    except APIError as error:
        print(
            f"VCM API: stage={stage}, "
            f"status={error.status}, "
            f"error={error.message}",
            flush=True,
        )

        return response(
            error.status,
            {
                "ok": False,
                "error": error.message,
            },
        )

    except (ValueError, TypeError) as error:
        log_error(error, stage)

        if stage == "parse_request":
            return response(
                400,
                {
                    "ok": False,
                    "error": "invalid_request",
                },
            )

        return response(
            500,
            {
                "ok": False,
                "error": "internal_error",
            },
        )

    except Exception as error:
        log_error(error, stage)

        return response(
            500,
            {
                "ok": False,
                "error": "internal_error",
            },
        )