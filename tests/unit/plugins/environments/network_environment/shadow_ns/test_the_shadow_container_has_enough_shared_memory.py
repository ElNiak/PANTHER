"""The simulator's container is started with the shared memory Shadow asks for.

Its documentation asks for a larger /dev/shm than the 64 MB that Docker gives a
container whose ``docker run`` names no size. Docker is stood in.
"""

import pytest


@pytest.mark.parametrize("services", [None, "server", "picoquic-pair"])
def test_the_container_is_started_with_the_shared_memory_shadow_asks_for(
    stand_in, tmp_path, services
):
    """The options give the size once, as one word, and turn seccomp off."""
    shadow = stand_in.set_up_shadow(tmp_path, services)
    daemon = stand_in.Docker(*stand_in.service_images(shadow))

    stand_in.launch(shadow, daemon)

    [words] = [words for words in daemon.commands if words[1] == "run"]
    assert [word for word in words if "shm-size" in word] == ["--shm-size=1024g"]
    # Docker gives what follows the image to the container, as its command
    image = words.index("/bin/bash") - 1
    assert stand_in.tagged(words[image]) == daemon.container["image"]
    assert words.index("--shm-size=1024g") < image
    # Shadow's documentation also asks to disable seccomp: this option does it
    assert "--privileged" in words[:image]
