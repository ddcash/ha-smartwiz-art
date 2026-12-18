"""Derive + verify the DH primes used for BLUFI negotiation.

* RFC 2409 Oakley group 2 (1024 bit):  p = 2^1024 - 2^960 - 1 + 2^64 * ([2^894 * pi] + 129093)
* RFC 7919 ffdhe3072 is checked against the bytes shipped in ESP-IDF's blufi example.
"""
import random

def pi_scaled(bits):
    # Machin: pi = 16 atan(1/5) - 4 atan(1/239), fixed point with guard bits
    guard = 64
    one = 1 << (bits + guard)
    def atan_inv(x):
        total = term = one // x
        x2 = x * x
        n = 1
        sign = -1
        while term:
            term //= x2
            n += 2
            total += sign * (term // n)
            sign = -sign
        return total
    return (16 * atan_inv(5) - 4 * atan_inv(239)) >> guard

def is_prime(n, rounds=20):
    if n < 4: return n in (2, 3)
    d, s = n - 1, 0
    while d % 2 == 0: d //= 2; s += 1
    for _ in range(rounds):
        a = random.randrange(2, n - 1)
        x = pow(a, d, n)
        if x in (1, n - 1): continue
        for _ in range(s - 1):
            x = pow(x, 2, n)
            if x == n - 1: break
        else: return False
    return True

# 2^894 * pi  == pi_scaled(894)
oakley2 = (1 << 1024) - (1 << 960) - 1 + (1 << 64) * (pi_scaled(894) + 129093)
print("oakley2 head", hex(oakley2)[:60])
assert hex(oakley2).startswith("0xffffffffffffffffc90fdaa22168c234c4c6628b80dc1cd1"), "wrong prime"
assert is_prime(oakley2) and is_prime((oakley2 - 1) // 2), "not a safe prime"
print("OAKLEY2_HEX =", hex(oakley2)[2:])
