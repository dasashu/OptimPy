"""Use case registry: maps the use case id chosen in Step 1 to its module (one file per use case)."""

from . import uc_2_1_power_off, uc_2_2_psm, uc_2_3_edrx, uc_2_4_mqtt, uc_2_5_psm_sleep  # one file per use case

REGISTRY = {  # id -> module with NAME and run(ctx)
    "2.1": uc_2_1_power_off,  # Power On -> UDP -> Power Off
    "2.2": uc_2_2_psm,  # Power On -> UDP -> PSM
    "2.3": uc_2_3_edrx,  # Power On -> UDP -> eDRX
    "2.4": uc_2_4_mqtt,  # Power On -> MQTT publish -> PSM / eDRX
    "2.5": uc_2_5_psm_sleep,  # Power On -> PSM deep sleep, DTR wake, no data
}
