import base64, hashlib, hmac

def digest_header(body: bytes) -> str:
    return "SHA-256=" + base64.b64encode(hashlib.sha256(body).digest()).decode()

def signature_string(headers: dict, url_path: str, method: str,
                     signed=("digest",)) -> tuple[str, str]:
    names, sig = [], ""
    for h in signed:
        if names: names.append(" "); sig += "\n"
        names.append(h)
        if h == "(request-target)":
            sig += f"(request-target): {method.lower()} {url_path}"
        else:
            sig += f"{h}: {headers[h]}"
    return " ".join(names), sig

def authorization_header(service_key: str, header_names: str, sig_string: str,
                         key_id: str) -> str:
    mac = hmac.new(service_key.encode(), sig_string.encode(), hashlib.sha256).digest()
    return (f'Signature keyId="{key_id}",algorithm="hs2019",'
            f'headers="{header_names}",signature="{base64.b64encode(mac).decode()}"')