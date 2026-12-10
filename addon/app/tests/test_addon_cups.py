from pass_app.addon import options_to_env


def test_cups_from_label_device_field():
    env = options_to_env({"label_printer": "cups", "label_device": "_D450_2@192.168.1.27:631"})
    assert env["PASS_LABEL_PRINTER"] == "cups://_D450_2@192.168.1.27:631"


def test_cups_queue_fields_still_win():
    env = options_to_env({"label_printer": "cups", "label_device": "/dev/usb/lp0",
                          "cups_queue": "_D450_2", "cups_server": "192.168.1.27:631"})
    assert env["PASS_LABEL_PRINTER"] == "cups://_D450_2@192.168.1.27:631"
