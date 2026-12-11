"""Video disc support: DVD, Blu-ray and UHD Blu-ray.

disc      – finds the mounted disc, works out its type, reads DVD IFO / Blu-ray MPLS
            structures and computes TheDiscDB's content hash
makemkv   – runs `makemkvcon` (DVD, Blu-ray, UHD) and parses its robot output
ffmpeg    – rips through FFmpeg using the system's libdvdcss / libaacs (DVD, Blu-ray)
identify  – TheDiscDB (disc hash → titles and episodes) and TMDB lookups
naming    – Jellyfin-style folder and file names
ripper    – rips the chosen titles, verifies them, tags them and writes the log
"""
