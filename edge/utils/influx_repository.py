"""Repositorio desacoplado de persistencia y consulta en InfluxDB v2 para el nodo Edge."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import math
import os
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv  # type: ignore
from influxdb_client import InfluxDBClient, Point, WritePrecision  # type: ignore
from influxdb_client.client.write_api import SYNCHRONOUS  # type: ignore

logger = logging.getLogger(__name__)


def _cargar_zona_horaria(tz_name: str):
    """Carga la zona horaria IANA con respaldo seguro si falta tzdata."""
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        if tz_name == "America/Hermosillo":
            logger.warning(
                "[INFLUX][WARN] tzdata no disponible para '%s'; usando respaldo fijo UTC-07:00.",
                tz_name,
            )
            return timezone(timedelta(hours=-7), name="America/Hermosillo")
        logger.warning(
            "[INFLUX][WARN] Zona horaria '%s' no encontrada; usando UTC.",
            tz_name,
        )
        return timezone.utc


def _to_float(valor: Any) -> float | None:
    """Convierte a float finito o retorna None si es nulo/inválido."""
    if valor is None:
        return None
    try:
        num = float(valor)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _to_int(valor: Any, default: int = 0) -> int:
    """Convierte a int de forma segura para contadores enteros."""
    if valor is None:
        return default
    try:
        return int(valor)
    except (TypeError, ValueError):
        return default


def _escape_flux_str(valor: str) -> str:
    """Escapa caracteres especiales para literales de cadena en Flux."""
    return str(valor).replace("\\", "\\\\").replace('"', '\\"')


class InfluxRepository:
    """Capa de acceso a InfluxDB v2 para lecturas crudas, ventanas y KPIs."""

    REQUIRED_ENV_VARS = (
        "INFLUXDB_URL",
        "INFLUXDB_TOKEN",
        "INFLUXDB_ORG",
        "INFLUXDB_BUCKET",
    )

    def __init__(self, env_path: str | Path | None = None, client: InfluxDBClient | None = None):
        ruta_env = (
            Path(env_path)
            if env_path is not None
            else Path(__file__).resolve().parent.parent / ".env"
        )
        if ruta_env.exists():
            load_dotenv(dotenv_path=ruta_env)

        faltantes = [var for var in self.REQUIRED_ENV_VARS if not (os.getenv(var) or "").strip()]
        if faltantes:
            raise ValueError(
                "Faltan variables obligatorias de InfluxDB en .env: " + ", ".join(faltantes)
            )

        self.url = os.environ["INFLUXDB_URL"].strip()
        self.token = os.environ["INFLUXDB_TOKEN"].strip()
        self.org = os.environ["INFLUXDB_ORG"].strip()
        self.bucket = os.environ["INFLUXDB_BUCKET"].strip()

        timeout_raw = (os.getenv("INFLUXDB_TIMEOUT_MS") or "10000").strip()
        try:
            timeout_ms = int(timeout_raw)
        except ValueError:
            timeout_ms = 10000
        self.timeout_ms = timeout_ms if timeout_ms > 0 else 10000

        self.timezone_name = (os.getenv("APP_TIMEZONE") or "America/Hermosillo").strip()
        self.tz = _cargar_zona_horaria(self.timezone_name)

        self.client = client or InfluxDBClient(
            url=self.url,
            token=self.token,
            org=self.org,
            timeout=self.timeout_ms,
        )
        self.write_api = self.client.write_api(write_options=SYNCHRONOUS)
        self.query_api = self.client.query_api()
        self._closed = False

    def close(self) -> None:
        """Cierra write_api y el cliente InfluxDB de forma idempotente."""
        if self._closed:
            return
        self._closed = True
        try:
            if self.write_api is not None:
                self.write_api.close()
        except Exception as exc:
            logger.error("[INFLUX][ERROR] close.write_api: %s", exc)
        try:
            if self.client is not None:
                self.client.close()
        except Exception as exc:
            logger.error("[INFLUX][ERROR] close.client: %s", exc)

    # ----------------------------------------------------------
    # Helpers de tiempo y escritura/lectura segura
    # ----------------------------------------------------------
    def _a_utc(self, dt: datetime) -> datetime:
        local_dt = dt.replace(tzinfo=self.tz) if dt.tzinfo is None else dt
        return local_dt.astimezone(timezone.utc)

    def _a_local(self, dt: datetime) -> datetime:
        utc_dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
        return utc_dt.astimezone(self.tz)

    def _rango_dia_utc(self, dt_ref: datetime) -> tuple[str, str]:
        ref_local = (
            dt_ref.replace(tzinfo=self.tz) if dt_ref.tzinfo is None else dt_ref.astimezone(self.tz)
        )
        inicio_local = ref_local.replace(hour=0, minute=0, second=0, microsecond=0)
        fin_local = inicio_local + timedelta(days=1)
        return (
            inicio_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            fin_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )

    def _escribir(self, metodo: str, record: Point | list[Point]) -> bool:
        try:
            if isinstance(record, list) and not record:
                return True
            self.write_api.write(bucket=self.bucket, org=self.org, record=record)
            return True
        except Exception as exc:
            logger.error("[INFLUX][ERROR] %s: %s", metodo, exc)
            print(f"[INFLUX][ERROR] {metodo}: {exc}")
            return False

    def _consultar(self, metodo: str, flux: str) -> list[Any]:
        try:
            return self.query_api.query(flux, org=self.org) or []
        except Exception as exc:
            logger.error("[INFLUX][ERROR] %s: %s", metodo, exc)
            print(f"[INFLUX][ERROR] {metodo}: {exc}")
            return []

    def verificar_salud(self) -> bool:
        """Comprueba si el servidor InfluxDB responde al ping."""
        try:
            return bool(self.client.ping())
        except Exception as exc:
            logger.error("[INFLUX][ERROR] verificar_salud: %s", exc)
            print(f"[INFLUX][ERROR] verificar_salud: {exc}")
            return False

    # ----------------------------------------------------------
    # Escritura: Lecturas crudas y resultados de KPIs/ventanas
    # ----------------------------------------------------------
    def guardar_lectura_cruda(
        self,
        campo: str,
        zona: str,
        sensor: str,
        variable: str,
        valor: float,
        dt: datetime,
    ) -> bool:
        val_float = _to_float(valor)
        if val_float is None:
            return False
        punto = (
            Point("lecturas_sensores")
            .tag("campo", str(campo))
            .tag("zona", str(zona))
            .tag("sensor", str(sensor))
            .tag("variable", str(variable))
            .field("valor", val_float)
            .time(self._a_utc(dt), WritePrecision.S)
        )
        return self._escribir("guardar_lectura_cruda", punto)

    def guardar_ventana_clima(
        self,
        ventana: datetime,
        temperatura_prom: float | None,
        humedad_aire_prom: float | None,
        dpv: float,
        dpd: float,
        campo: str = "campo1",
        zona: str = "maiz1",
    ) -> bool:
        punto = (
            Point("kpi_clima_ventana")
            .tag("campo", str(campo))
            .tag("zona", str(zona))
            .tag("kpi", "clima")
            .time(self._a_utc(ventana), WritePrecision.S)
        )
        tiene_campos = False
        for nombre, raw in (
            ("temperatura_prom", temperatura_prom),
            ("humedad_aire_prom", humedad_aire_prom),
            ("dpv", dpv),
            ("dpd", dpd),
        ):
            val = _to_float(raw)
            if val is not None:
                punto.field(nombre, val)
                tiene_campos = True
        if not tiene_campos:
            return False
        return self._escribir("guardar_ventana_clima", punto)

    def guardar_gdd(
        self,
        ventana: datetime,
        gdd_ventana: float,
        gdd_acumulado: float,
        etapa_fenologica: str,
        campo: str = "campo1",
        zona: str = "maiz1",
    ) -> bool:
        val_vent = _to_float(gdd_ventana)
        val_acum = _to_float(gdd_acumulado)
        if val_vent is None or val_acum is None:
            return False
        punto = (
            Point("kpi_gdd")
            .tag("campo", str(campo))
            .tag("zona", str(zona))
            .tag("kpi", "gdd")
            .tag("etapa_fenologica", str(etapa_fenologica))
            .field("gdd_ventana", val_vent)
            .field("gdd_acumulado", val_acum)
            .time(self._a_utc(ventana), WritePrecision.S)
        )
        return self._escribir("guardar_gdd", punto)

    def guardar_gdd_lote(
        self,
        registros: list[dict[str, Any]],
        campo: str = "campo1",
        zona: str = "maiz1",
    ) -> bool:
        """Persiste en lote registros históricos/demo de kpi_gdd."""
        puntos: list[Point] = []
        for reg in registros:
            val_vent = _to_float(reg.get("gdd_ventana"))
            val_acum = _to_float(reg.get("gdd_acumulado"))
            dt = reg.get("dt")
            if val_vent is None or val_acum is None or not isinstance(dt, datetime):
                continue
            puntos.append(
                Point("kpi_gdd")
                .tag("campo", str(campo))
                .tag("zona", str(zona))
                .tag("kpi", "gdd")
                .tag("etapa_fenologica", str(reg.get("etapa_fenologica", "Pre-emergencia")))
                .field("gdd_ventana", val_vent)
                .field("gdd_acumulado", val_acum)
                .time(self._a_utc(dt), WritePrecision.S)
            )
        return self._escribir("guardar_gdd_lote", puntos)

    def guardar_ventana_luminosidad(
        self,
        ventana: datetime,
        luminosidad_prom: float,
        estado: str,
        campo: str = "campo1",
        zona: str = "invernadero1",
    ) -> bool:
        val_prom = _to_float(luminosidad_prom)
        if val_prom is None:
            return False
        punto = (
            Point("kpi_luminosidad_ventana")
            .tag("campo", str(campo))
            .tag("zona", str(zona))
            .tag("kpi", "eficiencia_fotosintetica")
            .tag("estado", str(estado))
            .field("luminosidad_prom", val_prom)
            .time(self._a_utc(ventana), WritePrecision.S)
        )
        return self._escribir("guardar_ventana_luminosidad", punto)

    def guardar_resumen_luminosidad(
        self,
        dt: datetime,
        kpi: dict[str, Any],
        campo: str = "campo1",
        zona: str = "invernadero1",
    ) -> bool:
        eficiencia = _to_float(kpi.get("eficiencia_fotosintetica"))
        if eficiencia is None:
            return False
        conteo = kpi.get("conteo_estados") or {}
        punto = (
            Point("kpi_luminosidad_resumen")
            .tag("campo", str(campo))
            .tag("zona", str(zona))
            .tag("kpi", "eficiencia_fotosintetica")
            .field("eficiencia_fotosintetica", eficiencia)
            .field("ventanas_diurnas", _to_int(kpi.get("ventanas_diurnas")))
            .field("ventanas_totales", _to_int(kpi.get("ventanas_totales")))
            .field("gris", _to_int(conteo.get("Gris")))
            .field("azul", _to_int(conteo.get("Azul")))
            .field("verde", _to_int(conteo.get("Verde")))
            .field("rojo", _to_int(conteo.get("Rojo")))
            .time(self._a_utc(dt), WritePrecision.S)
        )
        return self._escribir("guardar_resumen_luminosidad", punto)

    def guardar_ventana_suelo_vivo(
        self,
        ventana: datetime,
        humedad_prom: float,
        estado: str,
        tasa_secado: float | None,
        horas_marchitez: float | None,
        tiempo_marchitez_txt: str,
        riesgo_cruzado_color: str,
        campo: str = "campo1",
        zona: str = "parcela1",
    ) -> bool:
        val_hum = _to_float(humedad_prom)
        if val_hum is None:
            return False
        punto = (
            Point("kpi_suelo_ventana")
            .tag("campo", str(campo))
            .tag("zona", str(zona))
            .tag("kpi", "tasa_secado")
            .tag("tipo_ventana", "vivo")
            .tag("estado", str(estado))
            .field("humedad_prom", val_hum)
            .field("tiempo_marchitez_txt", str(tiempo_marchitez_txt))
            .field("riesgo_cruzado_color", str(riesgo_cruzado_color))
            .time(self._a_utc(ventana), WritePrecision.S)
        )
        val_tasa = _to_float(tasa_secado)
        if val_tasa is not None:
            punto.field("tasa_secado", val_tasa)
        val_horas = _to_float(horas_marchitez)
        if val_horas is not None:
            punto.field("horas_marchitez", val_horas)
        return self._escribir("guardar_ventana_suelo_vivo", punto)

    def guardar_ventana_suelo_historico(
        self,
        ventana: datetime,
        humedad_prom: float,
        estado: str,
        campo: str = "campo1",
        zona: str = "parcela1",
    ) -> bool:
        val_hum = _to_float(humedad_prom)
        if val_hum is None:
            return False
        punto = (
            Point("kpi_suelo_ventana")
            .tag("campo", str(campo))
            .tag("zona", str(zona))
            .tag("kpi", "tasa_secado")
            .tag("tipo_ventana", "historico")
            .tag("estado", str(estado))
            .field("humedad_prom", val_hum)
            .time(self._a_utc(ventana), WritePrecision.S)
        )
        return self._escribir("guardar_ventana_suelo_historico", punto)

    # ----------------------------------------------------------
    # Consultas Flux (seguras ante bucket vacío)
    # ----------------------------------------------------------
    def obtener_ultimo_gdd(self, campo: str = "campo1", zona: str = "maiz1") -> float | None:
        flux = f'''
from(bucket: "{_escape_flux_str(self.bucket)}")
  |> range(start: 0)
  |> filter(fn: (r) => r._measurement == "kpi_gdd")
  |> filter(fn: (r) => r.campo == "{_escape_flux_str(campo)}" and r.zona == "{_escape_flux_str(zona)}")
  |> filter(fn: (r) => r._field == "gdd_acumulado")
  |> group()
  |> sort(columns: ["_time"])
  |> last()
'''
        tablas = self._consultar("obtener_ultimo_gdd", flux)
        for tabla in tablas:
            for record in tabla.records:
                val = _to_float(record.get_value())
                if val is not None:
                    return val
        return None

    def obtener_historial_gdd_diario(
        self, campo: str = "campo1", zona: str = "maiz1"
    ) -> list[dict[str, Any]]:
        flux = f'''
from(bucket: "{_escape_flux_str(self.bucket)}")
  |> range(start: 0)
  |> filter(fn: (r) => r._measurement == "kpi_gdd")
  |> filter(fn: (r) => r.campo == "{_escape_flux_str(campo)}" and r.zona == "{_escape_flux_str(zona)}")
  |> filter(fn: (r) => r._field == "gdd_acumulado")
  |> group()
  |> sort(columns: ["_time"])
'''
        tablas = self._consultar("obtener_historial_gdd_diario", flux)
        por_fecha: dict[str, float] = {}
        for tabla in tablas:
            for record in tabla.records:
                dt_utc = record.get_time()
                val = _to_float(record.get_value())
                if dt_utc is None or val is None:
                    continue
                fecha_local = self._a_local(dt_utc).strftime("%Y-%m-%d")
                por_fecha[fecha_local] = val
        return [
            {"fecha": fecha, "gdd_acumulado": por_fecha[fecha]}
            for fecha in sorted(por_fecha.keys())
        ]

    def obtener_historial_luminosidad_hoy(
        self,
        dt_ref: datetime,
        campo: str = "campo1",
        zona: str = "invernadero1",
    ) -> dict[str, float]:
        start_utc, stop_utc = self._rango_dia_utc(dt_ref)
        flux = f'''
from(bucket: "{_escape_flux_str(self.bucket)}")
  |> range(start: {start_utc}, stop: {stop_utc})
  |> filter(fn: (r) => r._measurement == "kpi_luminosidad_ventana")
  |> filter(fn: (r) => r.campo == "{_escape_flux_str(campo)}" and r.zona == "{_escape_flux_str(zona)}")
  |> filter(fn: (r) => r._field == "luminosidad_prom")
  |> group()
  |> sort(columns: ["_time"])
'''
        tablas = self._consultar("obtener_historial_luminosidad_hoy", flux)
        datos_hoy: dict[str, float] = {}
        for tabla in tablas:
            for record in tabla.records:
                dt_utc = record.get_time()
                val = _to_float(record.get_value())
                if dt_utc is None or val is None:
                    continue
                hora_corta = self._a_local(dt_utc).strftime("%H:%M")
                datos_hoy[hora_corta] = round(val, 2)
        return datos_hoy

    def obtener_historial_suelo_hoy(
        self,
        dt_ref: datetime,
        formato_corto: bool = True,
        campo: str = "campo1",
        zona: str = "parcela1",
    ) -> dict[str, float]:
        start_utc, stop_utc = self._rango_dia_utc(dt_ref)
        flux = f'''
from(bucket: "{_escape_flux_str(self.bucket)}")
  |> range(start: {start_utc}, stop: {stop_utc})
  |> filter(fn: (r) => r._measurement == "kpi_suelo_ventana")
  |> filter(fn: (r) => r.campo == "{_escape_flux_str(campo)}" and r.zona == "{_escape_flux_str(zona)}")
  |> filter(fn: (r) => r.tipo_ventana == "historico")
  |> filter(fn: (r) => r._field == "humedad_prom")
  |> group()
  |> sort(columns: ["_time"])
'''
        tablas = self._consultar("obtener_historial_suelo_hoy", flux)
        formato = "%H:%M" if formato_corto else "%H:%M:%S"
        datos_hoy: dict[str, float] = {}
        for tabla in tablas:
            for record in tabla.records:
                dt_utc = record.get_time()
                val = _to_float(record.get_value())
                if dt_utc is None or val is None:
                    continue
                clave = self._a_local(dt_utc).strftime(formato)
                datos_hoy[clave] = round(val, 2)
        return datos_hoy

    def obtener_muestras_suelo_recientes(
        self,
        span_seg: int,
        campo: str = "campo1",
        zona: str = "parcela1",
    ) -> list[tuple[datetime, float]]:
        segundos = max(1, int(span_seg))
        flux = f'''
from(bucket: "{_escape_flux_str(self.bucket)}")
  |> range(start: -{segundos}s)
  |> filter(fn: (r) => r._measurement == "kpi_suelo_ventana")
  |> filter(fn: (r) => r.campo == "{_escape_flux_str(campo)}" and r.zona == "{_escape_flux_str(zona)}")
  |> filter(fn: (r) => r.tipo_ventana == "vivo")
  |> filter(fn: (r) => r._field == "humedad_prom")
  |> group()
  |> sort(columns: ["_time"])
'''
        tablas = self._consultar("obtener_muestras_suelo_recientes", flux)
        muestras: list[tuple[datetime, float]] = []
        for tabla in tablas:
            for record in tabla.records:
                dt_utc = record.get_time()
                val = _to_float(record.get_value())
                if dt_utc is None or val is None:
                    continue
                dt_local_naive = self._a_local(dt_utc).replace(tzinfo=None)
                muestras.append((dt_local_naive, val))
        return muestras

    def obtener_ultimo_dpv(self, campo: str = "campo1", zona: str = "maiz1") -> float | None:
        flux = f'''
from(bucket: "{_escape_flux_str(self.bucket)}")
  |> range(start: -30d)
  |> filter(fn: (r) => r._measurement == "kpi_clima_ventana")
  |> filter(fn: (r) => r.campo == "{_escape_flux_str(campo)}" and r.zona == "{_escape_flux_str(zona)}")
  |> filter(fn: (r) => r._field == "dpv")
  |> group()
  |> sort(columns: ["_time"])
  |> last()
'''
        tablas = self._consultar("obtener_ultimo_dpv", flux)
        for tabla in tablas:
            for record in tabla.records:
                val = _to_float(record.get_value())
                if val is not None:
                    return val
        return None

    def obtener_serie_multisensor(
        self,
        ventana_minutos: int,
        horas_atras: int | None = None,
        modo_demo: bool = True,
        campo: str = "campo1",
        dt_ref: datetime | None = None,
    ) -> dict[str, Any]:
        """
        Consulta promedios sincronizados de temperatura, luminosidad y humedad_suelo
        agrupados en ventanas de `ventana_minutos` minutos desde `lecturas_sensores`.
        """
        every_min = max(1, int(ventana_minutos))
        variables = ("temperatura", "luminosidad", "humedad_suelo")
        ahora_ref = dt_ref if dt_ref is not None else datetime.now(self.tz)
        ahora_local = (
            ahora_ref.replace(tzinfo=self.tz)
            if ahora_ref.tzinfo is None
            else ahora_ref.astimezone(self.tz)
        )

        if horas_atras is not None:
            rango_flux = f"range(start: -{max(1, int(horas_atras))}h)"
        else:
            start_utc, stop_utc = self._rango_dia_utc(ahora_local)
            rango_flux = f"range(start: {start_utc}, stop: {stop_utc})"

        flux = f'''
from(bucket: "{_escape_flux_str(self.bucket)}")
  |> {rango_flux}
  |> filter(fn: (r) => r._measurement == "lecturas_sensores")
  |> filter(fn: (r) => r.campo == "{_escape_flux_str(campo)}")
  |> filter(fn: (r) => r.variable == "temperatura" or r.variable == "luminosidad" or r.variable == "humedad_suelo")
  |> filter(fn: (r) => r._field == "valor")
  |> group(columns: ["variable"])
  |> aggregateWindow(every: {every_min}m, fn: mean, createEmpty: false, timeSrc: "_start")
  |> sort(columns: ["_time"])
'''
        tablas = self._consultar("obtener_serie_multisensor", flux)
        mapa_valores: dict[datetime, dict[str, float]] = {}

        for tabla in tablas:
            for record in tabla.records:
                dt_raw = record.get_time()
                val = _to_float(record.get_value())
                variable = record.values.get("variable")
                if dt_raw is None or val is None or variable not in variables:
                    continue
                dt_utc = (
                    dt_raw.replace(tzinfo=timezone.utc)
                    if dt_raw.tzinfo is None
                    else dt_raw.astimezone(timezone.utc)
                )
                mapa_valores.setdefault(dt_utc, {})[variable] = round(val, 2)

        tiempos_ordenados = sorted(mapa_valores.keys())
        etiquetas = [self._a_local(dt).strftime("%H:%M") for dt in tiempos_ordenados]
        series = {
            var: [mapa_valores[dt].get(var, None) for dt in tiempos_ordenados]
            for var in variables
        }

        return {
            "modo_demo": bool(modo_demo),
            "intervalo_min": every_min,
            "actualizado_en": ahora_local.strftime("%H:%M:%S"),
            "etiquetas": etiquetas,
            "series": series,
        }

    def ejecutar_healthcheck(self) -> dict[str, Any]:
        """Escribe y consulta un punto aislado en `healthcheck_test` para validar E2E."""
        test_id = uuid4().hex
        ahora_utc = datetime.now(timezone.utc)
        valor_esperado = 1.0

        punto = (
            Point("healthcheck_test")
            .tag("origen", "edge_smoke_test")
            .tag("test_id", test_id)
            .field("valor", float(valor_esperado))
            .time(ahora_utc, WritePrecision.S)
        )
        self.write_api.write(bucket=self.bucket, org=self.org, record=punto)

        flux = f'''
from(bucket: "{_escape_flux_str(self.bucket)}")
  |> range(start: -5m)
  |> filter(fn: (r) => r._measurement == "healthcheck_test")
  |> filter(fn: (r) => r.test_id == "{test_id}")
  |> filter(fn: (r) => r._field == "valor")
  |> last()
'''
        tablas = self.query_api.query(flux, org=self.org) or []
        valor_leido = None
        tiempo_leido = None
        for tabla in tablas:
            for record in tabla.records:
                valor_leido = _to_float(record.get_value())
                tiempo_leido = record.get_time()

        if valor_leido is None:
            raise RuntimeError(
                f"El punto de prueba (test_id={test_id}) no se encontró al consultar Flux."
            )

        return {
            "ok": True,
            "test_id": test_id,
            "measurement": "healthcheck_test",
            "valor": valor_leido,
            "time_utc": tiempo_leido.isoformat() if tiempo_leido else None,
        }
