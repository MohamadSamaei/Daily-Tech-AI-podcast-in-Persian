import os
import yaml

def load_config():
    config_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "config.yaml")
    if os.path.exists(config_path):
        with open(config_path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    return {}

_config = load_config()

def get_secret(section: str, key: str, env_var_name: str) -> str:
    
    val = _config.get(section, {}).get(key)
    if val and not str(val).startswith("YOUR_"):
        return str(val)
    
    return os.environ.get(env_var_name, "")
