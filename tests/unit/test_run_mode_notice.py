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


def test_a_real_chain_names_the_network_and_the_subnet():
    text = run_mode_notice(False, {"real": 1, "simulated": 0}, "test", 65000)
    assert "subnet 65000 of the Bittensor test network" in text and "evaluated on H100 workers" in text
    assert "dev chain" not in text
    assert "Bittensor mainnet" in run_mode_notice(False, {"real": 1, "simulated": 0}, "finney", 65000)
    assert run_mode_notice(False, {"real": 0, "simulated": 0}, "test", 65000).startswith("Network mode")
