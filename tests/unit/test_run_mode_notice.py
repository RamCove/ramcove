from ramcove_api.services.public import run_mode_notice


def test_simulated_workers_on_the_dev_chain_say_simulation_mode():
    text = run_mode_notice(True, {"real": 0, "simulated": 2})
    assert text.startswith("Simulation mode") and "GPU workers are simulated" in text


def test_h100_workers_on_the_dev_chain_say_where_scores_come_from():
    text = run_mode_notice(True, {"real": 1, "simulated": 0})
    assert "evaluated on H100 workers" in text and "RamCove dev chain" in text
    assert "imulat" not in text


def test_mixed_workers_keep_the_simulated_label():
    text = run_mode_notice(True, {"real": 1, "simulated": 1})
    assert "H100 workers and simulated workers" in text and "labelled" in text


def test_a_real_chain_is_network_mode():
    assert run_mode_notice(False, {"real": 1, "simulated": 0}).startswith("Network mode")
