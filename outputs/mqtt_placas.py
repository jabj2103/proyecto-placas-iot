"""Publicador MQTT reutilizable para las decisiones del prototipo de placas.

Mantiene una sola conexión con el broker en lugar de abrir una por captura, y
espera a que el mensaje QoS 1 llegue al broker antes de continuar.
"""
from __future__ import annotations

import logging
from threading import Lock

import paho.mqtt.client as paho

logger = logging.getLogger(__name__)


class PublicadorMQTT:
    """Publica decisiones reutilizando una conexión MQTT.

    La conexión se crea de forma diferida: importar este módulo no exige que el
    broker esté levantado. Si el enlace cae, se reintenta antes de publicar.
    """

    def __init__(
        self, host: str, port: int, topic: str, client_id: str = "api_placas", timeout_s: float = 2.0
    ) -> None:
        self.host = host
        self.port = port
        self.topic = topic
        self.client_id = client_id
        self.timeout_s = timeout_s
        self._cliente: paho.Client | None = None
        self._bloqueo = Lock()

    def _cliente_conectado(self) -> paho.Client:
        if self._cliente is None:
            cliente = paho.Client(paho.CallbackAPIVersion.VERSION2, self.client_id)
            cliente.connect(self.host, self.port, 60)
            cliente.loop_start()
            self._cliente = cliente
            logger.info("Conexión MQTT reutilizable establecida con %s:%d.", self.host, self.port)
        elif not self._cliente.is_connected():
            self._cliente.reconnect()
            logger.warning("Conexión MQTT restablecida con %s:%d.", self.host, self.port)
        return self._cliente

    def publicar(self, payload: str, *, qos: int = 1) -> None:
        with self._bloqueo:
            cliente = self._cliente_conectado()
            info = cliente.publish(self.topic, payload, qos=qos, retain=False)
            info.wait_for_publish(timeout=self.timeout_s)
            if not info.is_published():
                raise OSError(f"No se publicó en {self.topic} antes de {self.timeout_s} s.")

    def esta_conectado(self) -> bool:
        with self._bloqueo:
            return self._cliente is not None and self._cliente.is_connected()

    def cerrar(self) -> None:
        with self._bloqueo:
            if self._cliente is None:
                return
            self._cliente.loop_stop()
            self._cliente.disconnect()
            self._cliente = None
