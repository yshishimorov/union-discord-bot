import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

logger = logging.getLogger("AutoRoleSync")

CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")


def safe_int(val: Any, default: int = 0) -> int:
    try:
        if val is None:
            return default
        cleaned = str(val).strip()
        return int(cleaned) if cleaned else default
    except (ValueError, TypeError):
        return default


@dataclass
class FamilyRule:
    """Правило для семьи/клана: несколько ролей на исходном сервере -> одна роль на союзном сервере."""
    name: str
    source_guild_id: int
    target_role_id: int
    target_role_name: str
    role_ids: Set[int] = field(default_factory=set)
    role_names: Set[str] = field(default_factory=set)
    roles_display: List[str] = field(default_factory=list)


DEFAULT_CONFIG: Dict[str, Any] = {
    "token": "YOUR_DISCORD_BOT_TOKEN_HERE",
    "target_guild_id": 0,
    "default_role_id": 1574011027551428678,
    "default_role_name": "marabunta",
    "give_default_if_no_family": True,
    "remove_default_if_has_family": True,
    "auto_sync_on_join": True,
    "auto_sync_on_source_role_update": True,
    "remove_roles_if_lost": False,
    "log_level": "INFO",
    "families": [
        {
            "family_name": "Faraday",
            "source_guild_id": 0,
            "target_role_id": 1574073995639132322,
            "target_role_name": "Faraday",
            "roles": [
                {"name": "test", "id": 78474848489},
                {"name": "junior", "id": 1117383882443075666},
                {"name": "faraday", "id": 12412412451}
            ]
        },
        {
            "family_name": "Savage",
            "source_guild_id": 0,
            "target_role_id": 1574023054265163808,
            "target_role_name": "Savage",
            "roles": [
                {"name": "Savage", "id": 1574023054265163808}
            ]
        },
        {
            "family_name": "Forbes",
            "source_guild_id": 0,
            "target_role_id": 1574073995639132322,
            "target_role_name": "Forbes",
            "roles": [
                {"name": "Forbes", "id": 0}
            ]
        },
        {
            "family_name": "Блаумы",
            "source_guild_id": 0,
            "target_role_id": 0,
            "target_role_name": "Блаумы",
            "roles": [
                {"name": "пример_роли_1", "id": 0}
            ]
        },
        {
            "family_name": "Анрайты",
            "source_guild_id": 0,
            "target_role_id": 0,
            "target_role_name": "Анрайты",
            "roles": [
                {"name": "пример_роли_1", "id": 0}
            ]
        }
    ],
    "mappings": []
}


class Config:
    def __init__(self, data: Dict[str, Any]):
        self.token: str = str(data.get("token", "")).strip()
        self.target_guild_id: int = safe_int(data.get("target_guild_id", 0))

        # Настройки роли по умолчанию (marabunta) для тех, у кого нет роли семьи
        self.default_role_id: int = safe_int(data.get("default_role_id", 0))
        self.default_role_name: str = str(data.get("default_role_name", "marabunta")).strip()
        self.give_default_if_no_family: bool = bool(data.get("give_default_if_no_family", True))
        self.remove_default_if_has_family: bool = bool(data.get("remove_default_if_has_family", True))

        self.auto_sync_on_join: bool = bool(data.get("auto_sync_on_join", True))
        self.auto_sync_on_source_role_update: bool = bool(data.get("auto_sync_on_source_role_update", True))
        self.remove_roles_if_lost: bool = bool(data.get("remove_roles_if_lost", False))
        self.log_level: str = str(data.get("log_level", "INFO")).upper()
        self.raw_mappings: List[Dict[str, Any]] = data.get("mappings", [])
        self.raw_families: List[Dict[str, Any]] = data.get("families", [])

        # Парсим правила семей (многие роли -> одна целевая роль)
        self.family_rules: List[FamilyRule] = []
        for fam in self.raw_families:
            fam_name = str(fam.get("family_name", "Без названия")).strip()
            source_gid = safe_int(fam.get("source_guild_id", 0))
            target_rid = safe_int(fam.get("target_role_id", 0))
            target_rname = str(fam.get("target_role_name", "")).strip()

            rule = FamilyRule(
                name=fam_name,
                source_guild_id=source_gid,
                target_role_id=target_rid,
                target_role_name=target_rname,
            )

            raw_roles = fam.get("roles", [])
            for r in raw_roles:
                if isinstance(r, dict):
                    rid = safe_int(r.get("id", 0))
                    rname = str(r.get("name", "")).strip()
                    if rid > 0:
                        rule.role_ids.add(rid)
                    if rname:
                        rule.role_names.add(rname.lower())
                    display_str = f"{rname} ({rid})" if (rname and rid) else (rname or str(rid))
                    rule.roles_display.append(display_str)
                elif isinstance(r, (int, float)):
                    rid = safe_int(r)
                    if rid > 0:
                        rule.role_ids.add(rid)
                        rule.roles_display.append(str(rid))
                elif isinstance(r, str):
                    if r.isdigit():
                        rid = safe_int(r)
                        rule.role_ids.add(rid)
                        rule.roles_display.append(str(rid))
                    else:
                        rule.role_names.add(r.strip().lower())
                        rule.roles_display.append(r.strip())

            self.family_rules.append(rule)

    @classmethod
    def load(cls) -> "Config":
        if not os.path.exists(CONFIG_PATH):
            logger.warning(f"Файл конфигурации не найден. Создан шаблон: {CONFIG_PATH}")
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(DEFAULT_CONFIG, f, indent=4, ensure_ascii=False)
            return cls(DEFAULT_CONFIG)

        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            return cls(data)
        except Exception as e:
            logger.error(f"Ошибка при чтении {CONFIG_PATH}: {e}")
            raise
