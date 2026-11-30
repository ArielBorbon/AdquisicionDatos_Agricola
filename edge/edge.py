from collections import deque
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import random
import signal
import threading
import time

from dotenv import load_dotenv  # type: ignore
import paho.mqtt.client as mqtt  # type: ignore

from utils.influx_repository import InfluxRepository
from utils.metricas_clima import (
    TEMP_BASE_MAIZ,
    TEMP_MEDIA_MENSUAL,
    calcular_dpd,
    calcular_dpv,
    calcular_gdh,
    gdd_random,
    obtener_etapa_fenologica,
)
from utils.metricas_luminosidad import clasificar_estado_luminosidad
from utils.metricas_suelo import (
    CAPACIDAD_CAMPO,
    MIN_PUNTOS_TASA,
    SALTO_RIEGO_PTS,
    SATURACION,
    UMBRAL_CAMBIO_PTS,
    clasificar_suelo,
    estado_suelo_final,
    estimar_tiempo_marchitez,
    evaluar_riesgo_cruzado,
)
from utils.topicos import TOPICO_REQUEST_HISTORIAL, TOPICO_SUELO, TOPICOS_ENTRADA, TOPICOS_SALIDA
from utils.ventana import obtener_ventana_minutos, obtener_ventana_seg

# Cargar variables de entorno desde edge/.env antes de leer configuración
load_dotenv(dotenv_path=Path(__file__).resolve().parent / ".env")

urlServidor = (os.getenv("URL") or "localhost").strip()
try:
    puerto = int((os.getenv("PORT") or "1883").strip())
except ValueError:
    puerto = 1883

def _leer_bool_env(nombre: str, default: bool) -> bool:
    raw = os.getenv(nombre)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "si", "on")


def _leer_int_env(nombre: str, default: int, minimo: int = 1) -> int:
    raw = os.getenv(nombre)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimo, int(raw.strip()))
    except ValueError:
        return default


SEED_GDD_DEMO = _leer_bool_env("SEED_GDD_DEMO", True)

id_cliente = "edge-gateway-principal"
mqtt_user = "edge_node"
mqtt_password = "password_seguro_edge"

# ==========================================================
# CONFIGURACIÓN DE TIEMPOS
#   MODO_DEMO = True  -> ciclos cortos para pruebas rápidas
#   MODO_DEMO = False -> tiempos para producción real
# ==========================================================
MODO_DEMO = True

MULTISENSOR_MODO_DEMO = _leer_bool_env("MULTISENSOR_MODO_DEMO", MODO_DEMO)
MULTISENSOR_VENTANA_DEMO_MIN = _leer_int_env("MULTISENSOR_VENTANA_DEMO_MIN", 1, minimo=1)
MULTISENSOR_VENTANA_PROD_MIN = _leer_int_env("MULTISENSOR_VENTANA_PROD_MIN", 30, minimo=1)
MULTISENSOR_HORAS_HISTORIAL_DEMO = _leer_int_env("MULTISENSOR_HORAS_HISTORIAL_DEMO", 2, minimo=1)
MULTISENSOR_VENTANA_MIN = (
    MULTISENSOR_VENTANA_DEMO_MIN if MULTISENSOR_MODO_DEMO else MULTISENSOR_VENTANA_PROD_MIN
)
MULTISENSOR_HORAS_HISTORIAL = (
    MULTISENSOR_HORAS_HISTORIAL_DEMO if MULTISENSOR_MODO_DEMO else None
)

if MODO_DEMO:
    VENTANA_CLIMA_SEG = 60                 # Temperatura / Humedad Aire / DPV / DPD (1 min)
    VENTANA_GDD_SEG = 60 * 5               # GDD (5 min)
    VENTANA_SUELO_SEG = 15                 # Promedio + semáforo en vivo (15 s)
    VENTANA_HIST_SUELO_SEG = 60            # Ventana histórica de suelo (1 min)
    SPAN_TASA_SEG = 120                    # Ventana de tendencia para tasa de secado (2 min)
else:
    VENTANA_CLIMA_SEG = 15 * 60            # Clima (15 min)
    VENTANA_GDD_SEG = 3600                 # GDD (1 hora)
    VENTANA_SUELO_SEG = 60                 # Promedio suelo (1 min)
    VENTANA_HIST_SUELO_SEG = 30 * 60       # Ventana histórica de suelo (30 min)
    SPAN_TASA_SEG = 3600                   # Ventana de tendencia (1 hora)

# Buffers de datos
buffers = {
    "campo1/parcelas/maiz1/temperatura/centigrados": [],
    "campo1/parcelas/maiz1/humedad/aire": [],
}
ventana_actual = None
ventana_gdd_actual = None

# Buffers de Iluminación
buffer_lum_30m = []
ventana_30m_actual = None
ultimo_despacho_grafica = None

# Estado persistente de Clima y Suelo (se inicializan en inicializar_estado)
repo: InfluxRepository | None = None
gdd_acumulado = 0.0
gdd_acumulado_anterior = 0.0
ultimo_dpv = None  # Almacena el DPV más reciente para la demanda cruzada

buffer_suelo = []
ventana_suelo_actual = None
buffer_suelo_hist = []
ventana_suelo_hist_actual = None
muestras_tasa = deque()  # Tuplas (datetime, promedio) para regresión de secado

evento_parada = threading.Event()
hay_datos_multisensor_nuevos = False


def inicializar_gdd_desde_influx() -> float:
    """
    Inicializa el GDD acumulado de forma idempotente desde InfluxDB:
      - Si kpi_gdd ya tiene registros, reanuda desde el último gdd_acumulado.
      - Si kpi_gdd está vacío y SEED_GDD_DEMO=true, siembra días históricos simulados.
      - Si kpi_gdd está vacío y SEED_GDD_DEMO=false, inicia en 0.0.
    """
    if repo is None:
        return 0.0

    ultimo_gdd = repo.obtener_ultimo_gdd()
    if ultimo_gdd is not None:
        print(f"[INFLUX] GDD reanudado desde InfluxDB: {round(ultimo_gdd, 2)}")
        return round(float(ultimo_gdd), 2)

    if not SEED_GDD_DEMO:
        print("[INFLUX] kpi_gdd vacío y SEED_GDD_DEMO=false. Iniciando GDD en 0.0.")
        return 0.0

    gdd_objetivo = gdd_random()
    fecha_actual = datetime.now()
    fecha_simulacion = fecha_actual - timedelta(days=1)

    gdd_acumulado_inverso = 0.0
    historial_inverso = []

    while gdd_acumulado_inverso < gdd_objetivo:
        mes = fecha_simulacion.month
        t_promedio_dia = TEMP_MEDIA_MENSUAL[mes] + random.uniform(-2.0, 2.0)
        gdd_diario = max(0.0, t_promedio_dia - TEMP_BASE_MAIZ)
        gdd_acumulado_inverso += gdd_diario
        historial_inverso.append(
            {
                "Fecha": fecha_simulacion.strftime("%Y-%m-%d"),
                "GDD": round(gdd_diario, 2),
            }
        )
        fecha_simulacion -= timedelta(days=1)

    historial_cronologico = list(reversed(historial_inverso))
    acumulado_real = 0.0
    registros_influx = []

    for registro in historial_cronologico:
        acumulado_real += registro["GDD"]
        acumulado_redondeado = round(acumulado_real, 2)
        dt_dia = datetime.strptime(f"{registro['Fecha']} 12:00:00", "%Y-%m-%d %H:%M:%S")
        etapa = obtener_etapa_fenologica(acumulado_redondeado)["nombre"]
        registros_influx.append(
            {
                "dt": dt_dia,
                "gdd_ventana": registro["GDD"],
                "gdd_acumulado": acumulado_redondeado,
                "etapa_fenologica": etapa,
            }
        )

    repo.guardar_gdd_lote(registros_influx)
    acumulado_final = round(acumulado_real, 2)
    print(
        f"[SIMULACIÓN] Historial GDD sembrado en InfluxDB. Objetivo: {gdd_objetivo}, "
        f"Acumulado final: {acumulado_final}, Días simulados: {len(historial_cronologico)}"
    )
    return acumulado_final


def inicializar_estado() -> None:
    """Inicializa el repositorio InfluxDB y precarga estado histórico al arrancar."""
    global repo, gdd_acumulado, gdd_acumulado_anterior, ultimo_dpv

    if repo is None:
        repo = InfluxRepository()

    gdd_acumulado = inicializar_gdd_desde_influx()
    gdd_acumulado_anterior = gdd_acumulado

    dpv_previo = repo.obtener_ultimo_dpv()
    if dpv_previo is not None:
        ultimo_dpv = dpv_previo
        print(f"[INFLUX] Último DPV recuperado: {ultimo_dpv} kPa")

    muestras_tasa.clear()
    for dt_muestra, prom in repo.obtener_muestras_suelo_recientes(SPAN_TASA_SEG):
        if muestras_tasa and prom - muestras_tasa[-1][1] >= SALTO_RIEGO_PTS:
            muestras_tasa.clear()
        muestras_tasa.append((dt_muestra, prom))
    if muestras_tasa:
        print(f"[INFLUX] Muestras de suelo precargadas para tasa de secado: {len(muestras_tasa)}")


def calcular_promedio(lista):
    return sum(lista) / len(lista) if lista else 0.0


def calcular_kpi_eficiencia_fotosintetica(valores) -> dict:
    conteo = {"Gris": 0, "Azul": 0, "Verde": 0, "Rojo": 0}
    for v in valores:
        estado = clasificar_estado_luminosidad(float(v))
        conteo[estado] += 1

    ventanas_diurnas = conteo["Azul"] + conteo["Verde"] + conteo["Rojo"]
    if ventanas_diurnas > 0:
        eficiencia = round((conteo["Verde"] / ventanas_diurnas) * 100, 2)
        proporciones = {
            "Azul": round((conteo["Azul"] / ventanas_diurnas) * 100, 2),
            "Verde": round((conteo["Verde"] / ventanas_diurnas) * 100, 2),
            "Rojo": round((conteo["Rojo"] / ventanas_diurnas) * 100, 2),
        }
    else:
        eficiencia = 0.0
        proporciones = {"Azul": 0.0, "Verde": 0.0, "Rojo": 0.0}

    return {
        "nombre": "Índice de Eficiencia Fotosintética Diaria",
        "eficiencia_fotosintetica": eficiencia,
        "ventanas_diurnas": ventanas_diurnas,
        "ventanas_totales": len(valores),
        "conteo_estados": conteo,
        "proporciones_diurnas_pct": proporciones,
    }


def despachar_historial_hoy(cliente, dt_actual, guardar_resumen: bool = False):
    global buffer_lum_30m, ventana_30m_actual
    fecha_hoy = dt_actual.strftime("%Y-%m-%d")
    datos = repo.obtener_historial_luminosidad_hoy(dt_actual) if repo is not None else {}

    if buffer_lum_30m and ventana_30m_actual:
        hora_corta = ventana_30m_actual.strftime("%H:%M")
        promedio_vivo = calcular_promedio(buffer_lum_30m)
        datos[hora_corta] = round(promedio_vivo, 2)

    kpi = calcular_kpi_eficiencia_fotosintetica(list(datos.values()))
    if guardar_resumen and repo is not None:
        repo.guardar_resumen_luminosidad(dt_actual, kpi)

    payload = {"fecha": fecha_hoy, "serie": datos, "kpi": kpi}
    cliente.publish(TOPICOS_SALIDA["lum_historial"], json.dumps(payload), qos=1)


def calcular_tasa_secado():
    if len(muestras_tasa) < MIN_PUNTOS_TASA:
        return None
    t0 = muestras_tasa[0][0]
    xs = [(t - t0).total_seconds() for t, _ in muestras_tasa]
    ys = [v for _, v in muestras_tasa]
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return None
    pendiente = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    if abs(pendiente * SPAN_TASA_SEG) < UMBRAL_CAMBIO_PTS:
        return 0.0
    return -pendiente * 3600.0  # Devuelve la tasa expresada en % por hora


def cerrar_ventana_suelo(cliente, ventana):
    global buffer_suelo
    if not buffer_suelo:
        return
    prom = calcular_promedio(buffer_suelo)
    buffer_suelo.clear()

    # Si hubo un salto brusco hacia arriba (riego/lluvia), se reinicia el historial de tasa
    if muestras_tasa and prom - muestras_tasa[-1][1] >= SALTO_RIEGO_PTS:
        muestras_tasa.clear()
    muestras_tasa.append((ventana, prom))

    while (ventana - muestras_tasa[0][0]).total_seconds() > SPAN_TASA_SEG:
        muestras_tasa.popleft()

    tasa = calcular_tasa_secado()
    txt_eta, horas = estimar_tiempo_marchitez(prom, tasa)

    print(
        f"[SUELO] Ventana {ventana.strftime('%H:%M:%S')}: {prom:.2f}% | "
        f"tasa={None if tasa is None else round(tasa, 2)} %/h | marchitez: {txt_eta}"
    )

    r_color, r_msg = evaluar_riesgo_cruzado(prom, horas, ultimo_dpv)
    if r_color is None:
        msg_demanda = (
            "Gris|Esperando datos atmosféricos (DPV)..."
            if ultimo_dpv is None
            else "Verde|Condiciones atmosféricas y de suelo estables."
        )
        riesgo_color_tag = "Gris" if ultimo_dpv is None else "Verde"
    else:
        msg_demanda = f"{r_color}|{r_msg}"
        riesgo_color_tag = r_color

    estado_final = estado_suelo_final(prom, horas, ultimo_dpv)
    estado_color_tag = estado_final.split("|")[0]

    if repo is not None:
        repo.guardar_ventana_suelo_vivo(
            ventana=ventana,
            humedad_prom=round(prom, 2),
            estado=estado_color_tag,
            tasa_secado=None if tasa is None else round(tasa, 2),
            horas_marchitez=None if horas is None else round(horas, 2),
            tiempo_marchitez_txt=txt_eta,
            riesgo_cruzado_color=riesgo_color_tag,
        )

    # Publicaciones MQTT hacia la capa web
    cliente.publish(TOPICOS_SALIDA["hum_suelo_prom"], str(round(prom, 2)), qos=1)
    cliente.publish(TOPICOS_SALIDA["hum_suelo_estado"], estado_final, qos=1)
    cliente.publish(TOPICOS_SALIDA["demanda_cruzada"], msg_demanda, qos=1)

    if tasa is not None:
        cliente.publish(TOPICOS_SALIDA["tasa_secado"], str(round(tasa, 2)), qos=1)
    cliente.publish(TOPICOS_SALIDA["tiempo_marchitez"], txt_eta, qos=1)


def calcular_resumen_suelo(valores):
    if not valores:
        return {}
    optimos = sum(1 for v in valores if CAPACIDAD_CAMPO <= v < SATURACION)
    riegos = sum(1 for a, b in zip(valores, valores[1:]) if b - a >= SALTO_RIEGO_PTS)
    return {
        "promedio": round(calcular_promedio(valores), 1),
        "min": round(min(valores), 1),
        "max": round(max(valores), 1),
        "pct_optimo": round(100 * optimos / len(valores)),
        "riegos": riegos,
    }


def despachar_historial_suelo(cliente, dt_actual):
    formato_corto = VENTANA_HIST_SUELO_SEG % 60 == 0
    serie = (
        repo.obtener_historial_suelo_hoy(dt_actual, formato_corto=formato_corto)
        if repo is not None
        else {}
    )
    payload = {"serie": serie, "resumen": calcular_resumen_suelo(list(serie.values()))}
    cliente.publish(TOPICOS_SALIDA["hum_suelo_historial"], json.dumps(payload), qos=1)


def registrar_historico_suelo(cliente, ventana, valores):
    if not valores:
        return
    prom = calcular_promedio(valores)
    estado_hist = clasificar_suelo(prom).split("|")[0]
    if repo is not None:
        repo.guardar_ventana_suelo_historico(
            ventana=ventana,
            humedad_prom=round(prom, 2),
            estado=estado_hist,
        )
    print(f"[EDGE] Histórico de suelo guardado ({ventana.strftime('%H:%M:%S')}): {round(prom, 2)}%")
    despachar_historial_suelo(cliente, ventana)


def manejar_suelo(cliente, dt_mensaje, valor):
    global ventana_suelo_actual, ventana_suelo_hist_actual
    ventana = obtener_ventana_seg(dt_mensaje, VENTANA_SUELO_SEG)
    if ventana_suelo_actual is None:
        ventana_suelo_actual = ventana
    if ventana > ventana_suelo_actual:
        cerrar_ventana_suelo(cliente, ventana_suelo_actual)
        ventana_suelo_actual = ventana
    buffer_suelo.append(valor)

    ventana_h = obtener_ventana_seg(dt_mensaje, VENTANA_HIST_SUELO_SEG)
    if ventana_suelo_hist_actual is None:
        ventana_suelo_hist_actual = ventana_h
    if ventana_h > ventana_suelo_hist_actual:
        registrar_historico_suelo(cliente, ventana_suelo_hist_actual, buffer_suelo_hist)
        buffer_suelo_hist.clear()
        ventana_suelo_hist_actual = ventana_h
    buffer_suelo_hist.append(valor)


# ==========================================================
# GESTOR MQTT Y PROCESAMIENTO PRINCIPAL
# ==========================================================
def on_connect(cliente, userdata, flags, reason_code, properties=None):
    print(f"Edge conectado al broker MQTT con código: {reason_code}")
    cliente.subscribe(TOPICOS_ENTRADA)
    if gdd_acumulado > 0:
        etapa_actual = obtener_etapa_fenologica(gdd_acumulado)
        payload_gdd = {
            "gdd_acumulado": round(gdd_acumulado, 2),
            "etapa_crecimiento": etapa_actual,
        }
        cliente.publish(TOPICOS_SALIDA["gdd"], json.dumps(payload_gdd), qos=1, retain=True)
    despachar_historial_multisensor(cliente)


def on_message(cliente, userdata, message):
    global buffers, ventana_actual, ventana_gdd_actual, buffer_lum_30m, ventana_30m_actual, ultimo_despacho_grafica, gdd_acumulado_anterior, hay_datos_multisensor_nuevos

    payload = message.payload.decode("utf-8")
    topico = message.topic

    # Peticiones de Historial (Dashboard recién conectado)
    if topico == TOPICO_REQUEST_HISTORIAL:
        print("\n[REQUEST] Despachando historial completo al Dashboard Web...")
        ahora = datetime.now()
        despachar_historial_hoy(cliente, ahora)
        despachar_historial_suelo(cliente, ahora)
        despachar_historial_gdd_diario(cliente)
        despachar_historial_multisensor(cliente)
        return

    # Lectura del payload (Fecha/Hora + Valor)
    try:
        str_fecha = payload[:19]
        str_valor = payload[19:].strip()
        dt_mensaje = datetime.strptime(str_fecha, "%d/%m/%Y %H:%M:%S")
        valor = float(str_valor)
    except ValueError:
        return

    # Sensor de Suelo
    if topico == TOPICO_SUELO:
        if message.retain:
            return
        if repo is not None:
            repo.guardar_lectura_cruda("campo1", "parcela1", "nova_e480", "humedad_suelo", valor, dt_mensaje)
        hay_datos_multisensor_nuevos = True
        manejar_suelo(cliente, dt_mensaje, valor)
        return

    # Sensor de Iluminación
    if topico == "campo1/invernaderos/invernadero1/luminosidad":
        if repo is not None:
            repo.guardar_lectura_cruda("campo1", "invernadero1", "ldr", "luminosidad", valor, dt_mensaje)
        hay_datos_multisensor_nuevos = True

        if valor <= 20:
            estado_lum = "Gris|Fotosíntesis mínima o nula.|Condición normal de noche. Si ocurre de día, revisar iluminación."
        elif valor <= 50:
            estado_lum = "Azul|Luz baja.|Retirar mallas sombra si están desplegadas."
        elif valor <= 85:
            estado_lum = "Verde|Rango ideal.|Condiciones ideales, no se requiere acción."
        else:
            estado_lum = "Rojo|Radiación extrema.|Desplegar malla sombra al 30% o 50% inmediatamente."

        cliente.publish(TOPICOS_SALIDA["lum_prom"], str(round(valor, 2)), qos=1)
        cliente.publish(TOPICOS_SALIDA["lum_estado"], estado_lum, qos=1)

        ventana_30m = obtener_ventana_minutos(dt_mensaje, 30)
        if ventana_30m_actual is None:
            ventana_30m_actual = ventana_30m

        if ventana_30m > ventana_30m_actual:
            prom_30m = calcular_promedio(buffer_lum_30m)
            estado_ventana = clasificar_estado_luminosidad(prom_30m)
            if repo is not None:
                repo.guardar_ventana_luminosidad(ventana_30m_actual, round(prom_30m, 2), estado_ventana)

            buffer_lum_30m.clear()
            ventana_30m_actual = ventana_30m
            despachar_historial_hoy(cliente, dt_mensaje, guardar_resumen=True)
            ultimo_despacho_grafica = dt_mensaje

        buffer_lum_30m.append(valor)
        if ultimo_despacho_grafica is None or (dt_mensaje - ultimo_despacho_grafica).total_seconds() >= 30:
            despachar_historial_hoy(cliente, dt_mensaje)
            ultimo_despacho_grafica = dt_mensaje
        return

    # Clima (Temperatura y Humedad Aire)
    if topico == "campo1/parcelas/maiz1/temperatura/centigrados":
        if repo is not None:
            repo.guardar_lectura_cruda("campo1", "maiz1", "dht11", "temperatura", valor, dt_mensaje)
        hay_datos_multisensor_nuevos = True
    elif topico == "campo1/parcelas/maiz1/humedad/aire" and repo is not None:
        repo.guardar_lectura_cruda("campo1", "maiz1", "dht11", "humedad_aire", valor, dt_mensaje)

    ventana_mensaje = obtener_ventana_seg(dt_mensaje, VENTANA_CLIMA_SEG)
    ventana_gdd_mensaje = obtener_ventana_seg(dt_mensaje, VENTANA_GDD_SEG)

    if ventana_actual is None:
        ventana_actual = ventana_mensaje
    if ventana_gdd_actual is None:
        ventana_gdd_actual = ventana_gdd_mensaje

    if ventana_mensaje > ventana_actual:
        procesar_y_publicar_clima(cliente, ventana_actual)
        ventana_actual = ventana_mensaje

    if ventana_gdd_mensaje > ventana_gdd_actual:
        gdd_generado_ventana = max(0.0, gdd_acumulado - gdd_acumulado_anterior)
        etapa_actual = obtener_etapa_fenologica(gdd_acumulado)

        if repo is not None:
            repo.guardar_gdd(
                ventana=ventana_gdd_actual,
                gdd_ventana=round(gdd_generado_ventana, 4),
                gdd_acumulado=round(gdd_acumulado, 2),
                etapa_fenologica=etapa_actual["nombre"],
            )

        payload_gdd = {
            "gdd_acumulado": round(gdd_acumulado, 2),
            "etapa_crecimiento": etapa_actual,
        }
        cliente.publish(TOPICOS_SALIDA["gdd"], json.dumps(payload_gdd), qos=1, retain=True)
        print(f"[EDGE] GDD publicado: {round(gdd_acumulado, 2)} | Etapa: {etapa_actual['nombre']}")

        gdd_acumulado_anterior = gdd_acumulado
        ventana_gdd_actual = ventana_gdd_mensaje

    if topico in buffers:
        buffers[topico].append(valor)


def procesar_y_publicar_clima(cliente, ventana):
    global buffers, gdd_acumulado, ultimo_dpv
    print(f"\n--- CIERRE DE VENTANA CLIMA EDGE ({VENTANA_CLIMA_SEG} s): {ventana.strftime('%H:%M:%S')} ---")

    lecturas_temp = buffers["campo1/parcelas/maiz1/temperatura/centigrados"]
    lecturas_hum = buffers["campo1/parcelas/maiz1/humedad/aire"]
    prom_temp = calcular_promedio(lecturas_temp)
    prom_hum_aire = calcular_promedio(lecturas_hum)
    print(f"Temperatura promedio: {prom_temp}")
    print(f"Humedad del aire promedio: {prom_hum_aire}")

    if prom_temp > 0 and prom_hum_aire > 0:
        dpv = calcular_dpv(prom_temp, prom_hum_aire)
        dpd = calcular_dpd(prom_temp, prom_hum_aire)
        print(f"Depresión de vapor: {dpv}")
        print(f"Déficit de punto de rocío: {dpd}")
        try:
            ultimo_dpv = float(dpv)
        except (TypeError, ValueError):
            pass
    else:
        dpv = dpd = 0.0

    if repo is not None and (lecturas_temp or lecturas_hum):
        repo.guardar_ventana_clima(
            ventana=ventana,
            temperatura_prom=round(prom_temp, 2) if lecturas_temp else None,
            humedad_aire_prom=round(prom_hum_aire, 2) if lecturas_hum else None,
            dpv=dpv,
            dpd=dpd,
        )

    gd = calcular_gdh(prom_temp)
    gdd_acumulado += gd * VENTANA_CLIMA_SEG / 86400.0

    cliente.publish(TOPICOS_SALIDA["temp_prom"], str(round(prom_temp, 2)), qos=1)
    cliente.publish(TOPICOS_SALIDA["hum_aire_prom"], str(round(prom_hum_aire, 2)), qos=1)
    cliente.publish(TOPICOS_SALIDA["dpv"], str(dpv), qos=1)
    cliente.publish(TOPICOS_SALIDA["dpd"], str(dpd), qos=1)

    for key in buffers:
        buffers[key].clear()


def despachar_historial_gdd_diario(cliente):
    if repo is None:
        return
    serie_gdd = repo.obtener_historial_gdd_diario()
    if not serie_gdd:
        return
    cliente.publish(TOPICOS_SALIDA["gdd_historial_diario"], json.dumps(serie_gdd), qos=1)
    print(f"[REQUEST] Historial diario de GDD despachado ({len(serie_gdd)} días).")


def despachar_historial_multisensor(cliente):
    if repo is not None:
        payload = repo.obtener_serie_multisensor(
            ventana_minutos=MULTISENSOR_VENTANA_MIN,
            horas_atras=MULTISENSOR_HORAS_HISTORIAL,
            modo_demo=MULTISENSOR_MODO_DEMO,
        )
    else:
        payload = {
            "modo_demo": bool(MULTISENSOR_MODO_DEMO),
            "intervalo_min": MULTISENSOR_VENTANA_MIN,
            "actualizado_en": datetime.now().strftime("%H:%M:%S"),
            "etiquetas": [],
            "series": {"temperatura": [], "luminosidad": [], "humedad_suelo": []},
        }
    cliente.publish(TOPICOS_SALIDA["multisensor_historial"], json.dumps(payload), qos=1, retain=True)


def iniciar_despachador_multisensor(cliente) -> threading.Thread:
    """Despachador periódico no bloqueante para la serie multisensor."""

    def _bucle():
        global hay_datos_multisensor_nuevos
        intervalo_ventana_seg = MULTISENSOR_VENTANA_MIN * 60
        tick_seg = min(30, intervalo_ventana_seg) if MULTISENSOR_MODO_DEMO else intervalo_ventana_seg
        ultimo_envio = time.monotonic()

        while not evento_parada.wait(timeout=tick_seg):
            if not cliente.is_connected():
                continue
            ahora_mono = time.monotonic()
            if MULTISENSOR_MODO_DEMO:
                debe_publicar = (
                    hay_datos_multisensor_nuevos or (ahora_mono - ultimo_envio) >= intervalo_ventana_seg
                )
            else:
                debe_publicar = True

            if debe_publicar:
                hay_datos_multisensor_nuevos = False
                ultimo_envio = ahora_mono
                despachar_historial_multisensor(cliente)

    hilo = threading.Thread(target=_bucle, name="multisensor-dispatcher", daemon=True)
    hilo.start()
    return hilo


if __name__ == "__main__":
    inicializar_estado()

    client_kwargs = {"client_id": id_cliente}
    if hasattr(mqtt, "CallbackAPIVersion"):
        client_kwargs["callback_api_version"] = mqtt.CallbackAPIVersion.VERSION2
    cliente = mqtt.Client(**client_kwargs)
    cliente.username_pw_set(username=mqtt_user, password=mqtt_password)
    cliente.on_connect = on_connect
    cliente.on_message = on_message

    def _detener_limpio(signum, frame):
        print(f"\n[EDGE] Señal {signum} recibida. Cerrando MQTT e InfluxDB...")
        evento_parada.set()
        try:
            cliente.disconnect()
        except Exception:
            pass

    signal.signal(signal.SIGINT, _detener_limpio)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _detener_limpio)

    iniciar_despachador_multisensor(cliente)

    try:
        cliente.connect(host=urlServidor, port=puerto)
        cliente.loop_forever()
    finally:
        evento_parada.set()
        try:
            cliente.disconnect()
        except Exception:
            pass
        if repo is not None:
            repo.close()
        print("[EDGE] Recursos liberados correctamente.")
