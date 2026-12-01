import asyncio
import logging
import sys
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

import disnake
from disnake.ext import commands

from config import Config, safe_int

# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)-8s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("AutoRoleSync")

config = Config.load()
logger.setLevel(getattr(logging, config.log_level, logging.INFO))

# Интенты: критически важен members = True для проверки ролей на серверах,
# а voice_states = True для отслеживания участников в голосовых каналах
intents = disnake.Intents.default()
intents.members = True
intents.guilds = True
intents.voice_states = True

bot = commands.Bot(
    command_prefix=commands.when_mentioned,
    intents=intents,
    reload=False,
)


@dataclass
class SyncResult:
    user_id: int
    target_member: Optional[disnake.Member] = None
    not_in_target: bool = False
    roles_to_add: List[disnake.Role] = field(default_factory=list)
    roles_to_remove: List[disnake.Role] = field(default_factory=list)
    roles_already_had: List[disnake.Role] = field(default_factory=list)
    matched_sources: List[Tuple[str, str, str]] = field(default_factory=list)  # (Сервер, Роль_источника, Роль_цели)
    errors: List[str] = field(default_factory=list)


def resolve_target_role_by_attrs(
    target_guild: disnake.Guild,
    target_role_id: int,
    target_role_name: str,
    fallback_name: str = "",
) -> Optional[disnake.Role]:
    """Находит целевую роль на союзном сервере по ID или названию."""
    if target_role_id > 0:
        role = target_guild.get_role(target_role_id)
        if role:
            return role

    # 1. Точное совпадение по target_role_name
    if target_role_name:
        role = disnake.utils.find(
            lambda r: r.name.strip().lower() == target_role_name.strip().lower(),
            target_guild.roles,
        )
        if role:
            return role

    # 2. Точное совпадение по fallback_name (family_name)
    if fallback_name:
        role = disnake.utils.find(
            lambda r: r.name.strip().lower() == fallback_name.strip().lower(),
            target_guild.roles,
        )
        if role:
            return role

    # 3. Поиск по подстроке (например, "Семья Savage" или "[Savage]")
    search_term = (target_role_name or fallback_name).strip().lower()
    if search_term:
        role = disnake.utils.find(
            lambda r: search_term in r.name.lower(),
            target_guild.roles,
        )
        if role:
            return role

    return None


def resolve_target_role(target_guild: disnake.Guild, mapping: dict) -> Optional[disnake.Role]:
    """Находит целевую роль для одиночного правила."""
    return resolve_target_role_by_attrs(
        target_guild,
        safe_int(mapping.get("target_role_id")),
        str(mapping.get("target_role_name") or "").strip(),
        str(mapping.get("description") or "").strip(),
    )


async def get_or_fetch_member(guild: disnake.Guild, user_id: int) -> Optional[disnake.Member]:
    """Получает участника из кэша или делает запрос к Discord API."""
    member = guild.get_member(user_id)
    if member is not None:
        return member
    try:
        return await guild.fetch_member(user_id)
    except (disnake.NotFound, disnake.HTTPException):
        return None


async def sync_member_roles(user_id: int, reason: str = "Синхронизация ролей") -> SyncResult:
    """
    Основная логика синхронизации:
    1. Ищет участника на союзном (целевом) сервере.
    2. Проверяет все остальные серверы бота согласно config.json (семейные правила и общие сопоставления).
    3. Выдает или снимает роли на союзном сервере.
    """
    target_guild = bot.get_guild(config.target_guild_id)
    if not target_guild:
        res = SyncResult(user_id=user_id)
        res.errors.append(f"Целевой сервер с ID {config.target_guild_id} не найден. Проверьте target_guild_id.")
        return res

    target_member = await get_or_fetch_member(target_guild, user_id)
    if not target_member:
        return SyncResult(user_id=user_id, not_in_target=True)

    result = SyncResult(user_id=user_id, target_member=target_member)
    bot_member = target_guild.me

    if not bot_member.guild_permissions.manage_roles:
        result.errors.append(f"У бота нет права 'Управление ролями' (Manage Roles) на сервере {target_guild.name}!")
        return result

    desired_target_roles: Set[disnake.Role] = set()
    all_managed_target_roles: Set[disnake.Role] = set()

    # 1. СЕМЕЙНЫЕ ПРАВИЛА: Несколько внутренних ролей семьи -> 1 общая роль семьи на союзном сервере
    for family in config.family_rules:
        target_role = resolve_target_role_by_attrs(
            target_guild,
            family.target_role_id,
            family.target_role_name,
            fallback_name=family.name,
        )
        if not target_role:
            logger.debug(f"Не удалось найти целевую роль для семьи '{family.name}'")
            continue

        all_managed_target_roles.add(target_role)

        if family.source_guild_id > 0:
            source_guilds = [bot.get_guild(family.source_guild_id)]
        else:
            source_guilds = [g for g in bot.guilds if g.id != target_guild.id]

        matched_family = False
        for s_guild in source_guilds:
            if not s_guild:
                continue
            source_member = await get_or_fetch_member(s_guild, user_id)
            if not source_member:
                continue

            for role in source_member.roles:
                r_name_clean = role.name.strip().lower()
                if (role.id in family.role_ids) or (r_name_clean in family.role_names):
                    desired_target_roles.add(target_role)
                    result.matched_sources.append(
                        (s_guild.name, f"{role.name} [Семья: {family.name}]", target_role.name)
                    )
                    matched_family = True
                    break

            if matched_family:
                break

    # 2. ОДИНОЧНЫЕ ПРАВИЛА MAPPINGS (если настроены)
    for mapping in config.raw_mappings:
        target_role = resolve_target_role(target_guild, mapping)
        if not target_role:
            desc = mapping.get("description", "Без описания")
            logger.debug(f"Не удалось найти целевую роль для правила: '{desc}'")
            continue

        all_managed_target_roles.add(target_role)
        match_by = str(mapping.get("match_by", "name")).strip().lower()
        matched = False

        if match_by == "name":
            source_role_name = str(mapping.get("source_role_name") or "").strip().lower()
            raw_allowed = mapping.get("source_guild_ids", []) or []
            allowed_guild_ids = {safe_int(gid) for gid in raw_allowed if safe_int(gid) > 0}

            for guild in bot.guilds:
                if guild.id == target_guild.id:
                    continue
                if allowed_guild_ids and guild.id not in allowed_guild_ids:
                    continue

                source_member = await get_or_fetch_member(guild, user_id)
                if not source_member:
                    continue

                for role in source_member.roles:
                    if role.name.strip().lower() == source_role_name:
                        desired_target_roles.add(target_role)
                        result.matched_sources.append((guild.name, role.name, target_role.name))
                        matched = True
                        break
                if matched:
                    break

        elif match_by == "id":
            source_guild_id = safe_int(mapping.get("source_guild_id"))
            source_role_id = safe_int(mapping.get("source_role_id"))

            source_guild = bot.get_guild(source_guild_id)
            if source_guild:
                source_member = await get_or_fetch_member(source_guild, user_id)
                if source_member:
                    if any(r.id == source_role_id for r in source_member.roles):
                        source_role = source_guild.get_role(source_role_id)
                        role_title = source_role.name if source_role else f"ID:{source_role_id}"
                        desired_target_roles.add(target_role)
                        result.matched_sources.append((source_guild.name, role_title, target_role.name))

    current_roles = set(target_member.roles)

    # 3. РОЛЬ ПО УМОЛЧАНИЮ (marabunta) ДЛЯ ТЕХ, У КОГО НЕТ РОЛИ СЕМЬИ
    default_role = None
    if config.default_role_id > 0 or config.default_role_name:
        default_role = resolve_target_role_by_attrs(
            target_guild,
            config.default_role_id,
            config.default_role_name,
            fallback_name="marabunta",
        )
        if default_role:
            all_managed_target_roles.add(default_role)

    if default_role and config.give_default_if_no_family:
        if not desired_target_roles:
            # У человека нет ни одной роли семьи -> выдаем роль по умолчанию (marabunta)
            desired_target_roles.add(default_role)
            result.matched_sources.append(("Союзный сервер", "Без семьи (выдана marabunta)", default_role.name))
        else:
            # У человека ЕСТЬ роль семьи -> если у него была marabunta, снимаем её
            if config.remove_default_if_has_family and default_role in current_roles:
                if default_role >= bot_member.top_role:
                    result.errors.append(
                        f"Нельзя снять роль по умолчанию '{default_role.name}', так как она выше роли бота в иерархии."
                    )
                else:
                    if default_role not in result.roles_to_remove:
                        result.roles_to_remove.append(default_role)

    # Определяем роли для добавления
    for role in desired_target_roles:
        if role in current_roles:
            result.roles_already_had.append(role)
        else:
            if role >= bot_member.top_role:
                result.errors.append(
                    f"Роль '{role.name}' находится ВЫШЕ роли бота в иерархии! Переместите роль бота выше роли '{role.name}' в настройках сервера."
                )
            else:
                result.roles_to_add.append(role)

    # Определяем роли для удаления (только если опция remove_roles_if_lost включена)
    if config.remove_roles_if_lost:
        for role in all_managed_target_roles:
            if role in current_roles and role not in desired_target_roles:
                if role >= bot_member.top_role:
                    result.errors.append(
                        f"Нельзя снять роль '{role.name}', так как она выше роли бота в иерархии."
                    )
                else:
                    result.roles_to_remove.append(role)

    # Применяем изменения на целевом сервере
    try:
        if result.roles_to_add:
            await target_member.add_roles(*result.roles_to_add, reason=reason)
            logger.info(
                f"[ВЫДАНО] {target_member} ({target_member.id}) получил роли: "
                f"{', '.join(r.name for r in result.roles_to_add)}"
            )

        if result.roles_to_remove:
            await target_member.remove_roles(*result.roles_to_remove, reason=f"{reason} (роль снята/не подтверждена)")
            logger.info(
                f"[СНЯТО] У {target_member} ({target_member.id}) сняты роли: "
                f"{', '.join(r.name for r in result.roles_to_remove)}"
            )
    except disnake.Forbidden as e:
        result.errors.append(f"Ошибка прав Discord (Forbidden): {e}")
        logger.error(f"Forbidden при изменении ролей для {target_member}: {e}")
    except Exception as e:
        result.errors.append(f"Неизвестная ошибка: {e}")
        logger.exception(f"Исключение при изменении ролей для {target_member}: {e}")

    return result


@bot.event
async def on_ready():
    logger.info("=" * 60)
    logger.info(f"Бот успешно запущен: {bot.user} (ID: {bot.user.id})")
    logger.info(f"Всего серверов подключено: {len(bot.guilds)}")

    target_guild = bot.get_guild(config.target_guild_id)
    if not target_guild:
        logger.error(
            f"ВНИМАНИЕ! Целевой союзный сервер с ID {config.target_guild_id} НЕ НАЙДЕН среди серверов бота!"
        )
        logger.error("Проверьте правильность 'target_guild_id' в config.json и добавлен ли бот на этот сервер.")
    else:
        logger.info(f"Целевой союзный сервер: '{target_guild.name}' (ID: {target_guild.id})")
        bot_member = target_guild.me
        if not bot_member.guild_permissions.manage_roles:
            logger.warning(
                f"У бота НЕТ разрешения 'Управление ролями' (Manage Roles) на сервере '{target_guild.name}'!"
            )
        else:
            logger.info("Разрешение 'Управление ролями' на целевом сервере: ПОДТВЕРЖДЕНО")
        logger.info(f"Наивысшая роль бота: '{bot_member.top_role.name}' (позиция: {bot_member.top_role.position})")

    logger.info("Список внешних серверов, с которых бот считывает роли:")
    for guild in bot.guilds:
        if guild.id == config.target_guild_id:
            continue
        logger.info(f"  • '{guild.name}' (ID: {guild.id}, участников: {guild.member_count})")

    logger.info("Кэширование участников на всех серверах...")
    for guild in bot.guilds:
        try:
            await guild.chunk()
        except Exception as e:
            logger.debug(f"Chunk info: {guild.name}: {e}")
    logger.info("Готово! Бот активен и готов к синхронизации.")
    logger.info("=" * 60)


@bot.event
async def on_member_join(member: disnake.Member):
    """Срабатывает, когда человек заходит на целевой сервер."""
    if not config.auto_sync_on_join:
        return
    if member.guild.id != config.target_guild_id:
        return
    if member.bot:
        return

    logger.info(f"Новый участник зашел на целевой сервер: {member} ({member.id}). Проверяем роли...")
    await asyncio.sleep(1.0)
    res = await sync_member_roles(member.id, reason="Автовыдача при входе на союзный сервер")
    if res.roles_to_add:
        logger.info(f"Участнику {member} выданы роли при входе: {[r.name for r in res.roles_to_add]}")


@bot.event
async def on_member_update(before: disnake.Member, after: disnake.Member):
    """Срабатывает при выдаче/снятии ролей на внешних серверах."""
    if not config.auto_sync_on_source_role_update:
        return
    if after.guild.id == config.target_guild_id:
        return
    if after.bot:
        return
    if before.roles == after.roles:
        return

    logger.debug(f"Изменение ролей у {after} на сервере '{after.guild.name}'. Запуск синхронизации...")
    await sync_member_roles(after.id, reason=f"Обновление роли на сервере {after.guild.name}")


# ==========================================
#              СЛЭШ-КОМАНДЫ
# ==========================================


@bot.slash_command(
    name="sync",
    description="Проверить свои роли с других серверов и получить роль на этом сервере",
)
async def cmd_sync(inter: disnake.ApplicationCommandInteraction):
    """Команда для самостоятельной синхронизации ролей участником."""
    if inter.guild_id != config.target_guild_id:
        await inter.response.send_message(
            "❌ Эту команду можно использовать только на основном сервере мероприятия!",
            ephemeral=True,
        )
        return

    await inter.response.defer(ephemeral=True)

    result = await sync_member_roles(inter.author.id, reason="Ручная синхронизация /sync")

    embed = disnake.Embed(title="🔄 Результат синхронизации ролей", color=disnake.Color.blue())

    if result.matched_sources:
        sources_text = "\n".join(
            f"• Сервер **{guild}**: роль `{src_role}` ➔ выдается `{tgt_role}`"
            for guild, src_role, tgt_role in result.matched_sources
        )
        embed.add_field(name="Найденные роли на внешних серверах", value=sources_text, inline=False)
    else:
        embed.add_field(
            name="Найденные роли",
            value="У вас не найдено подходящих ролей на подключенных серверах.",
            inline=False,
        )

    if result.roles_to_add:
        added_text = ", ".join(f"`{r.name}`" for r in result.roles_to_add)
        embed.add_field(name="✅ Выдано новых ролей", value=added_text, inline=False)
        embed.color = disnake.Color.green()

    if result.roles_already_had:
        had_text = ", ".join(f"`{r.name}`" for r in result.roles_already_had)
        embed.add_field(name="ℹ️ Уже имелись у вас", value=had_text, inline=False)

    if result.roles_to_remove:
        removed_text = ", ".join(f"`{r.name}`" for r in result.roles_to_remove)
        embed.add_field(name="🗑️ Снято ролей", value=removed_text, inline=False)

    if result.errors:
        errors_text = "\n".join(f"⚠️ {e}" for e in result.errors)
        embed.add_field(name="Ошибки / Предупреждения", value=errors_text, inline=False)
        embed.color = disnake.Color.red()

    await inter.edit_original_response(embed=embed)


@bot.slash_command(
    name="sync_user",
    description="[Админ] Синхронизировать роли конкретного пользователя",
    default_member_permissions=disnake.Permissions(manage_roles=True),
)
async def cmd_sync_user(
    inter: disnake.ApplicationCommandInteraction,
    user: disnake.Member = commands.Param(description="Пользователь для проверки"),
):
    """Синхронизация конкретного участника администратором."""
    if inter.guild_id != config.target_guild_id:
        await inter.response.send_message(
            "❌ Команда доступна только на целевом сервере!", ephemeral=True
        )
        return

    await inter.response.defer(ephemeral=True)

    result = await sync_member_roles(user.id, reason=f"Синхронизация админом {inter.author}")

    embed = disnake.Embed(
        title=f"Синхронизация участника {user.display_name}",
        color=disnake.Color.green() if not result.errors else disnake.Color.orange(),
    )

    if result.matched_sources:
        sources_text = "\n".join(
            f"• Сервер **{guild}**: `{src_role}` ➔ `{tgt_role}`"
            for guild, src_role, tgt_role in result.matched_sources
        )
        embed.add_field(name="Найденные совпадения", value=sources_text, inline=False)
    else:
        embed.add_field(name="Совпадения", value="Совпадений ролей не найдено.", inline=False)

    if result.roles_to_add:
        embed.add_field(
            name="✅ Выдано ролей",
            value=", ".join(f"`{r.name}`" for r in result.roles_to_add),
            inline=False,
        )

    if result.roles_already_had:
        embed.add_field(
            name="ℹ️ Уже имелись",
            value=", ".join(f"`{r.name}`" for r in result.roles_already_had),
            inline=False,
        )

    if result.roles_to_remove:
        embed.add_field(
            name="🗑️ Снято ролей",
            value=", ".join(f"`{r.name}`" for r in result.roles_to_remove),
            inline=False,
        )

    if result.errors:
        embed.add_field(
            name="⚠️ Ошибки",
            value="\n".join(result.errors),
            inline=False,
        )

    await inter.edit_original_response(embed=embed)


@bot.slash_command(
    name="debug_user",
    description="[Админ] Посмотреть информацию о пользователе на всех серверах бота",
    default_member_permissions=disnake.Permissions(manage_roles=True),
)
async def cmd_debug_user(
    inter: disnake.ApplicationCommandInteraction,
    user: disnake.User = commands.Param(description="Пользователь для проверки"),
):
    """Показывает, на каких серверах бота находится пользователь и какие роли у него есть."""
    await inter.response.defer(ephemeral=True)

    embed = disnake.Embed(
        title=f"Отладка участника: {user} ({user.id})",
        color=disnake.Color.blurple(),
    )

    found_any = False
    for guild in bot.guilds:
        member = await get_or_fetch_member(guild, user.id)
        if member:
            found_any = True
            roles = [r.name for r in member.roles if r.name != "@everyone"]
            roles_str = ", ".join(roles) if roles else "*нет ролей*"
            is_target = " ⭐ (ОСНОВНОЙ СЕРВЕР)" if guild.id == config.target_guild_id else ""
            embed.add_field(
                name=f"Сервер: {guild.name}{is_target}",
                value=f"Роли: {roles_str}",
                inline=False,
            )

    if not found_any:
        embed.description = "Пользователь не найден ни на одном из подключенных серверов бота."

    await inter.edit_original_response(embed=embed)


@bot.slash_command(
    name="sync_all",
    description="[Админ] Массово синхронизировать роли ВСЕХ участников на целевом сервере",
    default_member_permissions=disnake.Permissions(administrator=True),
)
async def cmd_sync_all(inter: disnake.ApplicationCommandInteraction):
    """Массовая синхронизация всех участников сервера."""
    if inter.guild_id != config.target_guild_id:
        await inter.response.send_message(
            "❌ Эту команду можно запускать только на основном сервере мероприятия!",
            ephemeral=True,
        )
        return

    await inter.response.defer(ephemeral=True)
    target_guild = bot.get_guild(config.target_guild_id)

    members = [m for m in target_guild.members if not m.bot]
    total = len(members)
    await inter.edit_original_response(
        content=f"⏳ Начинаю массовую синхронизацию для **{total}** участников... Пожалуйста, подождите."
    )

    updated_count = 0
    errors_count = 0

    for idx, member in enumerate(members, start=1):
        res = await sync_member_roles(member.id, reason="Массовая синхронизация /sync_all")
        if res.roles_to_add or res.roles_to_remove:
            updated_count += 1
        if res.errors:
            errors_count += 1

        # Защита от Discord rate limit
        await asyncio.sleep(0.3)

        if idx % 20 == 0 or idx == total:
            logger.info(f"Прогресс /sync_all: {idx}/{total}")

    await inter.edit_original_response(
        content=(
            f"✅ **Массовая синхронизация завершена!**\n"
            f"• Проверено участников: **{total}**\n"
            f"• Обновлены роли у: **{updated_count}** чел.\n"
            f"• Ошибок: **{errors_count}**"
        )
    )


@bot.slash_command(
    name="list_roles",
    description="[Админ] Показать список всех ролей текущего сервера с их ID (для настройки config.json)",
    default_member_permissions=disnake.Permissions(manage_roles=True),
)
async def cmd_list_roles(inter: disnake.ApplicationCommandInteraction):
    """Выводит список всех ролей сервера с их ID для удобного копирования в конфиг."""
    guild = inter.guild
    roles = [r for r in reversed(guild.roles) if r.name != "@everyone"]

    if not roles:
        await inter.response.send_message("На сервере нет созданных ролей.", ephemeral=True)
        return

    lines = []
    for r in roles:
        lines.append(f"`{r.id}` ➔ **{r.name}** (Позиция: {r.position})")

    chunks = [lines[i:i + 20] for i in range(0, len(lines), 20)]
    embeds = []
    for idx, chunk in enumerate(chunks, start=1):
        embed = disnake.Embed(
            title=f"Роли сервера '{guild.name}' (Часть {idx}/{len(chunks)})",
            description="\n".join(chunk),
            color=disnake.Color.teal(),
        )
        embeds.append(embed)

    await inter.response.send_message(embeds=embeds[:10], ephemeral=True)


@bot.slash_command(
    name="list_guilds",
    description="[Админ] Показать список всех серверов, где находится бот, с их ID",
    default_member_permissions=disnake.Permissions(administrator=True),
)
async def cmd_list_guilds(inter: disnake.ApplicationCommandInteraction):
    """Выводит список всех серверов бота."""
    lines = []
    for g in bot.guilds:
        is_target = " ⭐ [ОСНОВНОЙ СЕРВЕР]" if g.id == config.target_guild_id else ""
        lines.append(f"`{g.id}` ➔ **{g.name}** (Участников: {g.member_count}){is_target}")

    embed = disnake.Embed(
        title=f"Серверы бота (Всего: {len(bot.guilds)})",
        description="\n".join(lines),
        color=disnake.Color.gold(),
    )
    await inter.response.send_message(embed=embed, ephemeral=True)


@bot.slash_command(
    name="reload_config",
    description="[Админ] Перезагрузить файл config.json без перезапуска бота",
    default_member_permissions=disnake.Permissions(administrator=True),
)
async def cmd_reload_config(inter: disnake.ApplicationCommandInteraction):
    """Перезагружает config.json на лету."""
    global config
    try:
        config = Config.load()
        logger.setLevel(getattr(logging, config.log_level, logging.INFO))
        await inter.response.send_message(
            f"✅ Файл `config.json` успешно перезагружен!\n"
            f"• Семейных правил: **{len(config.family_rules)}**\n"
            f"• Одиночных правил: **{len(config.raw_mappings)}**\n"
            f"• Целевой сервер ID: `{config.target_guild_id}`",
            ephemeral=True,
        )
        logger.info(f"Конфиг перезагружен администратором {inter.author}")
    except Exception as e:
        await inter.response.send_message(f"❌ Ошибка при чтении config.json: {e}", ephemeral=True)


@bot.slash_command(
    name="mappings",
    description="[Админ] Показать текущие активные правила сопоставления ролей",
    default_member_permissions=disnake.Permissions(manage_roles=True),
)
async def cmd_mappings(inter: disnake.ApplicationCommandInteraction):
    """Показывает текущие правила сопоставления."""
    target_guild = bot.get_guild(config.target_guild_id)
    target_name = target_guild.name if target_guild else f"ID: {config.target_guild_id} (не найден!)"

    embed = disnake.Embed(
        title="⚙️ Активные правила синхронизации",
        description=f"**Основной сервер мероприятия:** {target_name}\n"
                    f"**Автовыдача при входе:** {'Да' if config.auto_sync_on_join else 'Нет'}\n"
                    f"**Автовыдача при получении роли на внешнем сервере:** {'Да' if config.auto_sync_on_source_role_update else 'Нет'}\n"
                    f"**Снимать роль при потере на внешнем сервере:** {'Да' if config.remove_roles_if_lost else 'Нет'}",
        color=disnake.Color.blue(),
    )

    # Показываем правила для семей
    for i, fam in enumerate(config.family_rules, start=1):
        target_role = resolve_target_role_by_attrs(
            target_guild,
            fam.target_role_id,
            fam.target_role_name,
            fallback_name=fam.name,
        ) if target_guild else None
        target_display = target_role.mention if target_role else f"⚠️ НЕ НАЙДЕНА (ID: {fam.target_role_id}, имя: '{fam.target_role_name}')"
        src_display = f"ID: {fam.source_guild_id}" if fam.source_guild_id > 0 else "Все подключенные серверы"
        roles_text = ", ".join(f"`{r}`" for r in fam.roles_display) if fam.roles_display else "*не указаны*"

        details = (
            f"• Семейный сервер: `{src_display}`\n"
            f"• Внутренние роли семьи: {roles_text}\n"
            f"• Выдаваемая роль на союзном: {target_display}"
        )
        embed.add_field(name=f"👑 Семья #{i}: {fam.name}", value=details[:1024], inline=False)

    # Показываем одиночные правила
    for i, m in enumerate(config.raw_mappings, start=1):
        desc = m.get("description", f"Правило #{i}")
        match_by = str(m.get("match_by", "name")).lower()
        target_role = resolve_target_role(target_guild, m) if target_guild else None
        target_display = target_role.mention if target_role else f"⚠️ НЕ НАЙДЕНА (ID: {m.get('target_role_id')}, имя: '{m.get('target_role_name')}')"

        if match_by == "name":
            details = (
                f"• Поиск по названию роли: `{m.get('source_role_name')}`\n"
                f"• Серверы-источники: {'Все внешние' if not m.get('source_guild_ids') else m.get('source_guild_ids')}\n"
                f"• Целевая роль: {target_display}"
            )
        else:
            details = (
                f"• Сервер-источник ID: `{m.get('source_guild_id')}`\n"
                f"• Роль-источник ID: `{m.get('source_role_id')}`\n"
                f"• Целевая роль: {target_display}"
            )

        embed.add_field(name=f"⚙️ Сопоставление #{i}: {desc}", value=details[:1024], inline=False)

    # Показываем роль по умолчанию (marabunta)
    if config.default_role_id > 0 or config.default_role_name:
        default_role = resolve_target_role_by_attrs(
            target_guild,
            config.default_role_id,
            config.default_role_name,
            fallback_name="marabunta",
        ) if target_guild else None
        def_display = default_role.mention if default_role else f"⚠️ НЕ НАЙДЕНА (ID: {config.default_role_id}, имя: '{config.default_role_name}')"
        embed.add_field(
            name="🔰 Роль по умолчанию (для тех, у кого нет роли семьи)",
            value=(
                f"• Выдаваемая роль: {def_display}\n"
                f"• Выдавать если нет семьи: `{'Да' if config.give_default_if_no_family else 'Нет'}`\n"
                f"• Снимать при получении роли семьи: `{'Да' if config.remove_default_if_has_family else 'Нет'}`"
            ),
            inline=False,
        )

    await inter.response.send_message(embed=embed, ephemeral=True)


def format_members_list(members: List[disnake.Member], max_count: int = 20) -> str:
    """Форматирует список участников для эмбеда с защитой от превышения лимитов Discord."""
    if not members:
        return "*нет*"
    names = [m.display_name for m in members[:max_count]]
    res = ", ".join(f"`{name}`" for name in names)
    if len(members) > max_count:
        res += f" *(и еще {len(members) - max_count})*"
    return res


@bot.slash_command(
    name="voice_count",
    description="Счетчик: сколько участников с определенными ролями сейчас сидят в голосовых каналах",
)
async def cmd_voice_count(
    inter: disnake.ApplicationCommandInteraction,
    role: Optional[disnake.Role] = commands.Param(
        None,
        description="Конкретная роль для подсчета (если не указана, считаются роли мероприятия из конфига)",
    ),
    channel: Optional[disnake.VoiceChannel] = commands.Param(
        None,
        description="Конкретный голосовой канал (если не указан, проверяются все войсы сервера)",
    ),
    show_members: bool = commands.Param(
        False,
        description="Показать никнеймы участников (кто в войсе и кто отсутствует)",
    ),
    ephemeral: bool = commands.Param(
        False,
        description="Отправить ответ только вам (True) или в чат для всех (False)",
    ),
):
    guild = inter.guild
    if not guild:
        await inter.response.send_message("❌ Команда может быть вызвана только на сервере!", ephemeral=True)
        return

    await inter.response.defer(ephemeral=ephemeral)

    # Собираем всех участников, которые сейчас сидят в войсе в рамках фильтра
    if channel:
        voice_members = [m for m in channel.members if not m.bot]
        channels_in_scope = [channel]
    else:
        channels_in_scope = list(guild.voice_channels) + list(getattr(guild, "stage_channels", []))
        voice_members = []
        for ch in channels_in_scope:
            for m in ch.members:
                if not m.bot:
                    voice_members.append(m)

    total_in_voice = len(voice_members)
    scope_title = f"в канале #{channel.name}" if channel else "во всех голосовых каналах"

    # СЦЕНАРИЙ 1: Пользователь указал конкретную роль
    if role is not None:
        total_with_role = [m for m in guild.members if not m.bot and role in m.roles]
        in_voice_with_role = [m for m in voice_members if role in m.roles]
        not_in_voice_with_role = [m for m in total_with_role if m not in in_voice_with_role]

        pct = (len(in_voice_with_role) / len(total_with_role) * 100) if total_with_role else 0

        embed = disnake.Embed(
            title=f"🎙️ Статистика войса: {role.name}",
            description=(
                f"**Область проверки:** {scope_title}\n"
                f"• В голосовом канале: **{len(in_voice_with_role)}** из **{len(total_with_role)}** чел. (`{pct:.1f}%`)\n"
                f"• Всего участников с ролью на сервере: **{len(total_with_role)}**"
            ),
            color=role.color if role.color.value != 0 else disnake.Color.blurple(),
        )

        # Распределение участников с ролью по каналам
        if in_voice_with_role:
            channel_breakdown: Dict[str, List[disnake.Member]] = {}
            for m in in_voice_with_role:
                ch = m.voice.channel if m.voice else None
                if ch:
                    channel_breakdown.setdefault(ch.name, []).append(m)

            breakdown_lines = []
            for ch_name, ch_members in channel_breakdown.items():
                if show_members:
                    names_str = format_members_list(ch_members, max_count=15)
                    breakdown_lines.append(f"🔊 **{ch_name}** ({len(ch_members)}):\n  └ {names_str}")
                else:
                    breakdown_lines.append(f"🔊 **{ch_name}**: **{len(ch_members)}** чел.")

            embed.add_field(
                name="Голосовые каналы с участниками роли",
                value="\n".join(breakdown_lines)[:1024],
                inline=False,
            )

        if show_members and not_in_voice_with_role:
            absent_str = format_members_list(not_in_voice_with_role, max_count=25)
            embed.add_field(
                name=f"❌ Не в войсе ({len(not_in_voice_with_role)} чел.)",
                value=absent_str[:1024],
                inline=False,
            )

        await inter.edit_original_response(embed=embed)
        return

    # СЦЕНАРИЙ 2: Роль не указана -> анализируем все роли семей и сопоставлений из config.json
    roles_to_check: List[disnake.Role] = []
    seen_role_ids = set()

    for fam in config.family_rules:
        r = resolve_target_role_by_attrs(
            guild,
            fam.target_role_id,
            fam.target_role_name,
            fallback_name=fam.name,
        )
        if r and r.id not in seen_role_ids:
            seen_role_ids.add(r.id)
            roles_to_check.append(r)

    # Роль по умолчанию (marabunta)
    if config.default_role_id > 0 or config.default_role_name:
        def_r = resolve_target_role_by_attrs(
            guild,
            config.default_role_id,
            config.default_role_name,
            fallback_name="marabunta",
        )
        if def_r and def_r.id not in seen_role_ids:
            seen_role_ids.add(def_r.id)
            roles_to_check.append(def_r)

    for mapping in config.raw_mappings:
        r = resolve_target_role(guild, mapping)
        if r and r.id not in seen_role_ids:
            seen_role_ids.add(r.id)
            roles_to_check.append(r)

    embed = disnake.Embed(
        title=f"🎙️ Счетчик ролей в голосовых каналах",
        description=(
            f"**Сервер:** {guild.name}\n"
            f"**Область:** {scope_title}\n"
            f"**Всего людей в войсе:** **{total_in_voice}** чел."
        ),
        color=disnake.Color.green() if total_in_voice > 0 else disnake.Color.dark_gray(),
    )

    if roles_to_check:
        roles_stats_lines = []
        members_with_tracked_roles_in_voice = set()

        for r in roles_to_check:
            total_with_r = [m for m in guild.members if not m.bot and r in m.roles]
            in_voice_with_r = [m for m in voice_members if r in m.roles]
            for m in in_voice_with_r:
                members_with_tracked_roles_in_voice.add(m.id)

            pct = (len(in_voice_with_r) / len(total_with_r) * 100) if total_with_r else 0
            roles_stats_lines.append(
                f"• {r.mention}: **{len(in_voice_with_r)}** в войсе / {len(total_with_r)} всего (`{pct:.0f}%`)"
            )

        embed.add_field(
            name="📊 Роли мероприятия в войсе",
            value="\n".join(roles_stats_lines)[:1024],
            inline=False,
        )

        untracked_in_voice = [m for m in voice_members if m.id not in members_with_tracked_roles_in_voice]
        if untracked_in_voice:
            embed.add_field(
                name="👥 Без настроенных ролей мероприятия",
                value=f"В войсе сидят еще **{len(untracked_in_voice)}** чел. без отслеживаемых ролей.",
                inline=False,
            )
    else:
        embed.add_field(
            name="ℹ️ Настроенные роли не найдены",
            value=(
                "На этом сервере не найдено ролей из `config.json`.\n"
                "Вы можете указать конкретную роль в параметре команды: `/voice_count role:@ВашаРоль`"
            ),
            inline=False,
        )

    # Распределение по каналам (если каналов несколько и людей > 0)
    if not channel and total_in_voice > 0:
        active_channels = []
        for ch in channels_in_scope:
            count = len([m for m in ch.members if not m.bot])
            if count > 0:
                active_channels.append(f"🔊 **{ch.name}**: {count} чел.")

        if active_channels:
            embed.add_field(
                name="Голосовые комнаты с людьми",
                value="\n".join(active_channels[:15])[:1024],
                inline=False,
            )

    await inter.edit_original_response(embed=embed)


def main():
    if not config.token or config.token == "YOUR_DISCORD_BOT_TOKEN_HERE":
        logger.error("=" * 60)
        logger.error("ОШИБКА: Токен бота не указан в файле config.json!")
        logger.error("Откройте config.json и укажите 'token' и 'target_guild_id'.")
        logger.error("=" * 60)
        return

    logger.info("Подключение к Discord API...")
    bot.run(config.token)


if __name__ == "__main__":
    main()
