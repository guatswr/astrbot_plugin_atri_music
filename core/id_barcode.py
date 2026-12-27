"""Numeric Code 128 symbols for the NetEase archive masthead."""

import re

# ISO/IEC 15417 symbol widths, alternating bars and spaces in module units.
_WIDTHS = """
212222 222122 222221 121223 121322 131222 122213 122312 132212 221213
221312 231212 112232 122132 122231 113222 123122 123221 223211 221132
221231 213212 223112 312131 311222 321122 321221 312212 322112 322211
212123 212321 232121 111323 131123 131321 112313 132113 132311 211313
231113 231311 112133 112331 132131 113123 113321 133121 313121 211331
231131 213113 213311 213131 311123 311321 331121 312113 312311 332111
314111 221411 431111 111224 111422 121124 121421 141122 141221 112214
112412 122114 122411 142112 142211 241211 221114 413111 241112 134111
111242 121142 121241 114212 124112 124211 411212 421112 421211 212141
214121 412121 111143 111341 131141 114113 114311 411113 411311 113141
114131 311141 411131 211412 211214 211232 2331112
""".split()


def barcode_widths(number: str) -> tuple[int, ...]:
    """Encode 1–18 digits exactly, including odd lengths, with a modulo-103 check."""
    if not re.fullmatch(r"[0-9]{1,18}", number):
        return ()
    # Code C packs digit pairs. Use B for the final unpaired digit.
    if len(number) == 1:
        codes = [104, 16 + int(number)]
    else:
        codes = [105]
        codes.extend(int(number[i:i+2]) for i in range(0, len(number) - 1, 2))
        if len(number) % 2:
            codes.extend((100, 16 + int(number[-1])))
    check = codes[0] + sum(i * code for i, code in enumerate(codes[1:], 1))
    codes.extend((check % 103, 106))
    return tuple(int(width) for code in codes for width in _WIDTHS[code])
