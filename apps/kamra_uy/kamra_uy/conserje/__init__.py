"""El conserje (HR-386): kamra_uy conecta Kamra con el servicio que contesta los mensajes de los huéspedes
(services/conserje, HR-387). Los ajustes por propiedad (settings.py), la cola firmada de avisos, ajustes y supresiones
(outbox.py, client.py) y la señal «conserje» del vigía (health.py). Sin `conserje_base_url` en site_config.json, nada de
esto hace nada."""
