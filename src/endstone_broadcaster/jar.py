"""Read the upstream configuration schema without executing the downloaded JAR."""

import io
import struct
import zipfile


def config_version(path):
    """Read Constants.CONFIG_VERSION's Java ConstantValue field."""
    with zipfile.ZipFile(path) as jar:
        data = jar.read("com/rtm516/mcxboxbroadcast/core/Constants.class")
    stream = io.BytesIO(data)

    def read(size):
        value = stream.read(size)
        if len(value) != size:
            raise ValueError("Truncated broadcaster Constants.class")
        return value

    def u2():
        return struct.unpack(">H", read(2))[0]

    if read(4) != b"\xca\xfe\xba\xbe":
        raise ValueError("Invalid broadcaster Constants.class")
    read(4)  # minor and major class file versions
    pool = [None] * u2()
    index = 1
    sizes = {4: 4, 5: 8, 6: 8, 7: 2, 8: 2, 9: 4, 10: 4, 11: 4,
             12: 4, 15: 3, 16: 2, 17: 4, 18: 4, 19: 2, 20: 2}
    while index < len(pool):
        tag = read(1)[0]
        if tag == 1:
            pool[index] = read(u2()).decode("utf-8", errors="replace")
        elif tag == 3:
            pool[index] = struct.unpack(">i", read(4))[0]
        elif tag in sizes:
            read(sizes[tag])
        else:
            raise ValueError(f"Unknown Java constant pool tag {tag}")
        index += 2 if tag in (5, 6) else 1
    read(6)  # access flags, this class, super class
    read(2 * u2())  # interfaces
    for _ in range(u2()):
        u2()  # field access flags
        name, descriptor = pool[u2()], pool[u2()]
        for _ in range(u2()):
            attribute = pool[u2()]
            size = struct.unpack(">I", read(4))[0]
            if name == "CONFIG_VERSION" and descriptor == "I" and attribute == "ConstantValue" and size == 2:
                value = pool[u2()]
                if type(value) is not int or value < 1:
                    raise ValueError("Invalid broadcaster config schema")
                return value
            read(size)
    raise ValueError("Broadcaster JAR does not declare CONFIG_VERSION")
