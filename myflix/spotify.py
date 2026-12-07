"""Public Spotify selections shown before a profile is connected."""

BROWSE_SHELVES = (
    ("Playlists", "playlist", (
        ("Today’s Top Hits", "37i9dQZF1DXcBWIGoYBM5M", "ab67706f00000002ae9e9a623f64b07a8e706e68"),
        ("New Music Friday", "37i9dQZF1DX4JAvHpjipBk", "ab67706f000000026d171c79d904afa44b46a94b"),
        ("Chill Hits", "37i9dQZF1DX4WYpdgoIcn6", "ab67706f000000020408713c731caaf1f800615a"),
        ("Rock Classics", "37i9dQZF1DWXRqgorJj26U", "ab67706f00000002694bf33281695f3b7542a09a"),
        ("RapCaviar", "37i9dQZF1DX0XUsuxWHRQd", "ab67706f000000028895166680c92c7c6b049bde"),
        ("Peaceful Piano", "37i9dQZF1DX4sWSpwq3LiO", "ab67706f0000000270e1fb7db7b45809d6a80377"),
        ("Deep Focus", "37i9dQZF1DWZeKCadgRdKQ", "ab67706f000000026020f2f6476db518ef747da4"),
    )),
    ("Albums", "album", (
        ("Discovery", "2noRn2Aes5aoNVsU6iWThc", "ab67616d00001e021e81bff9807a9e629fce5ade"),
        ("OK Computer", "6dVIqQ8qmQ5GBnJ9shOYGE", "ab67616d00001e02c8b444df094279e70d0ed856"),
        ("Emotion (Deluxe)", "1DFixLWuPkv3KT3TnV35m3", "ab67616d00001e025618ee6467c0becf0dd23d68"),
        ("Kind Of Blue", "1weenld61qoidwYuZ1GESA", "ab67616d00001e02387a29c90de3b2398c29c34f"),
        ("The Dark Side of the Moon", "4LH4d3cOWNNsVw41Gqt2kv", "ab67616d00001e02db216ca805faf5fe35df4ee6"),
        ("After Hours", "4yP0hdKOZPNshxUOjY0cZj", "ab67616d00001e028863bc11d2aa12b54f5aeb36"),
    )),
    ("Songs", "track", (
        ("Never Gonna Give You Up", "4cOdK2wGLETKBW3PvgPWqT", "ab67616d00001e02baf89eb11ec7c657805d2da0"),
        ("Blinding Lights", "0VjIjW4GlUZAMYd2vXMi3b", "ab67616d00001e028863bc11d2aa12b54f5aeb36"),
        ("Cut To The Feeling", "11dFghVXANMlKmJXsNCbNl", "ab67616d00001e027359994525d219f64872d3b1"),
        ("Despacito", "6habFhsOp2NvshLv26DqMb", "ab67616d00001e02ef0d4234e1a645740f77d59c"),
        ("Time is Running Out", "2takcwOaAZWiXQijPHIx7B", "ab67616d00001e028cb690f962092fd44bbe2bf4"),
    )),
)

QUICK_PICKS = tuple(
    (kind, *items[index])
    for index in range(3)
    for _, kind, items in BROWSE_SHELVES
    if index < len(items)
)[:8]
