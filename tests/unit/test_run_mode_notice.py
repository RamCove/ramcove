from ramcove_api.services.public import run_mode_notice

NETUID = 65_000  # an example subnet number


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


def test_a_real_chain_is_described_without_naming_the_network():
    for network, netuid in (("test", NETUID), ("finney", NETUID)):
        text = run_mode_notice(False, {"real": 1, "simulated": 0}, network, netuid)
        assert "evaluated on H100 workers" in text and "wallet hotkeys" in text
        assert str(netuid) not in text and "test network" not in text and "mainnet" not in text
        assert "dev chain" not in text
    assert "wallet hotkeys" in run_mode_notice(False, {"real": 0, "simulated": 0}, "test", NETUID)
