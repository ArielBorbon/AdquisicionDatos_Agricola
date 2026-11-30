# CONTEXT.md — Sistema IoT de Adquisición de Datos Agrícolas

## 1. Propósito del Sistema
Sistema distribuido de monitoreo agrícola basado en IoT para la toma de decisiones sobre riego, radiación solar y desarrollo fenológico del cultivo de maíz. Procesa variables físicas en una capa Edge y visualiza indicadores clave (KPIs) en tiempo real e históricos en un dashboard web.

## 2. Arquitectura Actual y Alcance Activo
Flujo de comunicación:
`ESP32 (Sensores) --[MQTT]--> RabbitMQ (Broker) --[MQTT]--> Edge (edge/edge.py) --[MQTT]--> RabbitMQ --[WebSocket / Web-MQTT]--> Dashboard Web (dashboard_web/)`

### Componentes activos (EN ALCANCE)
- **Sensado (NO MODIFICAR firmware `.ino` salvo error crítico):**
  - `esp32_temperatura/esp32_temperatura.ino`: Sensor **DHT11** (GPIO 4) -> temperatura del aire y humedad relativa del aire.
  - `esp32_iluminacion/esp32_iluminacion.ino`: Sensor **LDR** (GPIO 35) -> luminosidad.
  - `esp32_humedadSuelo/esp32_humedadSuelo.ino`: Sensor **NOVA E480** (GPIO 34) -> humedad del suelo (cada 30 s).
- **Broker:** RabbitMQ en Windows 11 con plugins MQTT y Web-MQTT (WebSocket).
- **Capa Edge (OBJETIVO PRINCIPAL DE MIGRACIÓN):** `edge/edge.py` y módulos en `edge/utils/` (Python 3.14). Consume mensajes MQTT, calcula KPIs, gestiona persistencia y publica resultados a RabbitMQ.
- **Dashboard Web (AUDITAR Y ADAPTAR SI DEPENDE DE CSV):** `dashboard_web/app.js` (Node.js) y `dashboard_web/public/` (`index.html`, `index.css`, `index.js`).

### Componentes inactivos / legado (NO MODIFICAR)
- `edge/edge.py_LEGACY`
- `edge/recolector_datos_edge.py_LEGACY`
- `dashboard/dashboard.py`
- Archivos `.mdj` y guías `.txt` (solo actualizar documentación si se solicita explícitamente).
- `simulador_ldr.py` (mantener intacto para pruebas).

## 3. Definición de los 3 KPIs de Negocio

### KPI 1: Grados Día de Desarrollo Acumulados (GDA / GDD)
- **Fuente:** Temperatura del aire (DHT11).
- **Cultivo de referencia:** Maíz ($T_{base} = 10^\circ\text{C}$).
- **Fórmula:** $GDD = T_h - T_b$ (con piso en 0 si aplica en la lógica actual); $GDA = \sum GDD$ desde fecha de inicio. Nota: en el proyecto académico el periodo de cálculo puede estar escalado (p. ej. ventanas cortas proporcionales a unidades diarias); **respetar exactamente las fórmulas y frecuencias implementadas actualmente en `edge/utils/metricas_clima.py`**.
- **Umbrales fenológicos (GDD acumulados):**
  - Vegetativa: VE (65), V3 (150), V6 (235), V9 (340), V12 (450), VT (650).
  - Reproductiva: R1 (750), R2 (850), R3 (1000), R4 (1150), R5 (1300), R6 Madurez Fisiológica (1600).
- **Necesidad histórica:** Acumulación persistente (no perder el GDA al reiniciar `edge.py`) y serie histórica por periodo para la gráfica de puntos y líneas.

### KPI 2: Estado de Estrés Lumínico e Índice de Eficiencia Fotosintética Diaria
- **Fuente:** Luminosidad normalizada del LDR: `(Lectura_ADC / Resolución_Máxima) * 100`.
- **Cálculo:** Promedio en ventanas de tiempo (30 min conceptuales o ventana configurada en código) categorizado por umbrales fisiológicos (semáforo).
- **Eficiencia Diaria:** `(Ventanas en estado verde / Total de ventanas con luz diurna) * 100`.
- **Necesidad histórica:** Serie de promedios por ventana a lo largo del día actual y distribución por categoría para la gráfica de dona y línea histórica.
1
### KPI 3: Tasa de Secado del Suelo y Demanda Cruzada (DPV)
- **Fuentes:** Humedad del suelo (%) del sensor NOVA E480 + Déficit de Presión de Vapor (DPV en kPa) derivado de temperatura y humedad relativa del DHT11.
- **Fórmula:** `Tasa de secado (%/hora) = Humedad promedio ventana anterior (hace 1h) - Humedad promedio actual`. Positivo = pérdida hídrica; negativo = ganancia de humedad (riego/lluvia).
- **Semáforo de humedad del suelo:** Azul (80-100% asfixia radicular), Verde (50-79% óptimo), Amarillo (estrés leve), Rojo (0-29% punto de marchitez). *Respetar los límites exactos ya codificados en `edge/utils/metricas_suelo.py`.*
- **Necesidad histórica:** Comparación contra la ventana de humedad de hace 1 hora (incluso tras reinicios del Edge) y serie temporal para la gráfica de tendencia.

## 4. Objetivo de la Migración
Sustituir por completo el almacenamiento y lectura basados en archivos `.csv` por **InfluxDB v2** (cliente oficial `influxdb-client` en Python, y `@influxdata/influxdb-client` en Node.js únicamente si `dashboard_web/app.js` consume históricos directamente), preservando intactos los contratos MQTT/WebSocket, la lógica matemática de los KPIs y la interfaz visual del dashboard web.