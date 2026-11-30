"""Prueba de humo para validar conexión, escritura y consulta Flux en InfluxDB v2."""

from pathlib import Path
import sys

EDGE_DIR = Path(__file__).resolve().parent
if str(EDGE_DIR) not in sys.path:
    sys.path.insert(0, str(EDGE_DIR))

from utils.influx_repository import InfluxRepository


def main() -> int:
    repo = None
    try:
        repo = InfluxRepository(env_path=EDGE_DIR / ".env")
        print(
            f"[TEST] Conectando a {repo.url} | org='{repo.org}' | "
            f"bucket='{repo.bucket}' | tz='{repo.timezone_name}'"
        )

        if not repo.verificar_salud():
            print("[TEST][FAIL] InfluxDB no respondió al ping. Verifica URL y que el servicio esté activo.")
            return 1
        print("[TEST][OK] Ping a InfluxDB exitoso.")

        resultado = repo.ejecutar_healthcheck()
        print(
            f"[TEST][OK] Escritura y lectura Flux verificadas en '{resultado['measurement']}' "
            f"(test_id={resultado['test_id']}, valor={resultado['valor']}, time_utc={resultado['time_utc']})."
        )
        return 0
    except Exception as exc:
        print(f"[TEST][FAIL] Error en prueba de conexión InfluxDB: {exc}")
        return 1
    finally:
        if repo is not None:
            repo.close()


if __name__ == "__main__":
    raise SystemExit(main())
