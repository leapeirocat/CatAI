import json, os

CONFIG = {
    "services_key": "qztbjzBqJueQZLFkwTTJrieu8Vw3789u",
    "service_key_aichat": "1e381466e2043051d490aff787c79da33de1b0a89bfbb374f9fe1a774f077ea1",
    "key_id": "windows-158-release",
    "credential": "",                     # optional premium cookie value
    "upstream_base": "https://ai-chat.bsg.brave.com",
    "default_model": "automatic",
    "listen_host": "127.0.0.1",
    "listen_port": 8091,
    "verbose": True,
    "local_api_key": "pwned_by_cat_lol",
}

_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "leo_config.json")
if os.path.exists(_path):
    CONFIG.update(json.load(open(_path)))

UPSTREAM_HEADERS_TPL = {
    "x-brave-key": CONFIG["services_key"],
    "braveservicekey": CONFIG["services_key"],
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/158.0.0.0 Safari/537.36"),
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-Mode": "no-cors",
    "Sec-Fetch-Dest": "empty",
    "Priority": "u=4, i",
    "Pragma": "no-cache",
    "Cache-Control": "no-cache",
    "Accept-Encoding": "gzip, deflate",
}