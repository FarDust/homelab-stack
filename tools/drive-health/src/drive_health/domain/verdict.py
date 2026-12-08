"""One verdict per drive, in plain Spanish, so the dashboard, the console and the alerts say the same thing.

Thresholds and their sources: docs/adr/drive_health_monitoring_adr.md, section "Plain-Spanish verdicts".
"""

from __future__ import annotations

from drive_health.domain.models import Drive, Finding, Level, Verdict
from drive_health.domain.wording import decimal, number

ENDURANCE_WATCH_PERCENT = 90
ENDURANCE_REPLACE_PERCENT = 100
TEMPERATURE_LIMIT_CELSIUS = {"hdd": 50, "ssd": 70, "nvme": 70}

ACT_NOW = "Copiar hoy lo importante a otro disco y reemplazarlo; no guardar nada nuevo en él."
ACT_SOON = "Confirmar que sus datos tengan respaldo y comprar el reemplazo en las próximas semanas."
ACT_TREND = "Nada urgente; si la tendencia sube, preparar el reemplazo."
ACT_NONE = "Nada que hacer."
ACT_UNREADABLE = "Revisar que drive-health pueda leer el disco (permisos, adaptador USB o controlador)."

# NVMe critical warning bits (NVM Express base specification, SMART / Health Information log, byte 0).
# Temperature (bit 1) is transient and gets the same level as a hot SATA drive; the rest mean the drive is failing.
_NVME_TEMPERATURE_BIT = 0x02
_NVME_WARNING_BITS = (
    (0x01, "la reserva de repuesto bajó del mínimo"),
    (0x04, "la fiabilidad se degradó por errores internos"),
    (0x08, "el disco pasó a solo lectura"),
    (0x10, "falló la memoria de respaldo"),
)
ACT_COOL = "Revisar la ventilación alrededor del disco."


def _declared_failures(drive: Drive) -> list[Finding]:
    """The drive itself reports failure."""
    values = drive.values
    found: list[Finding] = []
    if values.get("smart_passed") == 0:
        text = "El propio disco se declara en falla (SMART); lo normal es que diga que está bien"
        found.append(Finding(Level.REPLACE_NOW, text, ACT_NOW))
    warning = int(values.get("critical_warning", 0))
    if warning & _NVME_TEMPERATURE_BIT:
        text = "Alarma de temperatura del propio disco; lo normal es ninguna"
        found.append(Finding(Level.WATCH, text, ACT_COOL))
    failing_bits = warning & ~_NVME_TEMPERATURE_BIT
    if failing_bits:
        reasons = ", ".join(t for bit, t in _NVME_WARNING_BITS if failing_bits & bit) or "aviso no documentado"
        found.append(Finding(Level.REPLACE_NOW, f"Alarma crítica del disco: {reasons}; lo normal es ninguna", ACT_NOW))
    spare = values.get("available_spare_percent")
    floor = values.get("available_spare_threshold_percent")
    if spare is not None and floor is not None and spare < floor:
        text = f"Repuestos internos al {number(spare)} %, bajo el mínimo del fabricante ({number(floor)} %)"
        found.append(Finding(Level.REPLACE_NOW, text, ACT_NOW))
    failing = values.get("failing_attributes", 0)
    if failing:
        text = f"{number(failing)} indicadores SMART bajo el umbral del fabricante; lo normal es 0"
        found.append(Finding(Level.REPLACE_NOW, text, ACT_NOW))
    if drive.self_test is not None and not drive.self_test.passed:
        text = "La última autoprueba del disco falló; lo normal es que la apruebe"
        found.append(Finding(Level.REPLACE_NOW, text, ACT_NOW))
    return found


def _defects(drive: Drive) -> list[Finding]:
    """Unreadable data. On a spinning disk a sector it cannot read is the failure itself; an SSD remaps more."""
    values = drive.values
    unreadable = Level.REPLACE_NOW if drive.media == "hdd" else Level.REPLACE_SOON
    action = ACT_NOW if unreadable is Level.REPLACE_NOW else ACT_SOON
    found: list[Finding] = []
    for key, level, act, template in (
        ("pending_sectors", unreadable, action, "{n} sectores que no se pueden leer, en espera de reemplazo"),
        ("offline_uncorrectable_sectors", unreadable, action, "{n} sectores ilegibles encontrados por el propio disco"),
        ("reported_uncorrectable_errors", Level.REPLACE_SOON, ACT_SOON, "{n} lecturas que el disco no pudo recuperar"),
        ("media_errors", Level.REPLACE_SOON, ACT_SOON, "{n} errores de datos que el disco no pudo corregir"),
        ("reallocated_sectors", Level.WATCH, ACT_TREND, "{n} sectores dañados ya reemplazados por repuestos"),
        ("spin_retries", Level.WATCH, ACT_TREND, "{n} arranques del motor que necesitaron reintento"),
    ):
        count = values.get(key, 0)
        if count > 0:
            found.append(Finding(level, template.format(n=number(count)) + "; lo normal es 0", act))
    crc = values.get("crc_errors", 0)
    if crc > 0:
        text = f"{number(crc)} errores de transmisión por el cable; lo normal es 0"
        action = "Revisar o cambiar el cable SATA y el puerto; el disco puede estar bien."
        found.append(Finding(Level.WATCH, text, action))
    return found


def _wear(drive: Drive) -> list[Finding]:
    values = drive.values
    found: list[Finding] = []
    used = values.get("endurance_used_percent")
    if used is not None and used >= ENDURANCE_REPLACE_PERCENT:
        text = f"Vida útil gastada {number(used)} %; el fabricante garantiza hasta 100 %"
        found.append(Finding(Level.REPLACE_SOON, text, ACT_SOON))
    elif used is not None and used >= ENDURANCE_WATCH_PERCENT:
        text = f"Vida útil gastada {number(used)} %; se avisa desde {ENDURANCE_WATCH_PERCENT} %"
        found.append(Finding(Level.WATCH, text, "Comprar el reemplazo antes de llegar a 100 %."))
    rated = drive.rating.load_cycles if drive.rating else None
    cycles = values.get("load_cycles")
    if rated and cycles is not None and cycles > rated:
        text = (
            f"El cabezal se ha estacionado {decimal(cycles / rated)} veces lo que garantiza el fabricante "
            f"({number(rated)} ciclos)"
        )
        found.append(Finding(Level.WATCH, text, "Nada urgente; revisar el ahorro de energía que estaciona el cabezal."))
    temperature = values.get("temperature_celsius")
    limit = TEMPERATURE_LIMIT_CELSIUS[drive.media]
    if temperature is not None and temperature > limit:
        # the limit, not the live value, keeps this text (a Prometheus label) stable between runs
        text = f"Temperatura sobre {limit} °C; lo normal es hasta {limit} °C"
        found.append(Finding(Level.WATCH, text, ACT_COOL))
    return found


def _healthy_reason(drive: Drive) -> str:
    """Positive evidence for "Bien", from values that change rarely (a label must not churn every run)."""
    values = drive.values
    parts: list[str] = []
    if any(key in values for key in ("reallocated_sectors", "pending_sectors", "media_errors")):
        parts.append("0 sectores dañados ni errores de lectura")
    used = values.get("endurance_used_percent")
    if used is not None:
        parts.append(f"vida útil gastada {number(used)} %")
    return "; ".join(parts) if parts else "Sin errores informados por el disco"


def judge(drive: Drive) -> Verdict:
    findings = _declared_failures(drive) + _defects(drive) + _wear(drive)
    if "smart_passed" not in drive.values:
        text = "El disco no entrega su estado SMART; lo normal es que lo entregue"
        findings.append(Finding(Level.UNKNOWN, text, ACT_UNREADABLE))
    ordered = tuple(sorted(findings, key=lambda f: f.level, reverse=True))  # stable: rule order within a level
    if not ordered:
        return Verdict(Level.OK, (), _healthy_reason(drive), ACT_NONE)
    worst = ordered[0]
    more = len(ordered) - 1
    reason = worst.text if more == 0 else f"{worst.text} (y {more} aviso{'s' if more > 1 else ''} más)"
    return Verdict(worst.level, ordered, reason, worst.action)


def legacy_status(level: Level) -> int:
    """`drive_health_status` of 0.1: 0 ok, 1 watch, 2 fail. Deprecated; removed in 0.3."""
    if level is Level.REPLACE_NOW:
        return 2
    return 0 if level is Level.OK else 1
