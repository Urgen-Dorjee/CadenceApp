from services.tracklist import (
    classify_collection,
    clean_title,
    flag_short_tracks,
    make_track,
    format_ts,
    listed_films,
    numbered_songs,
    parse_timestamps,
    tracks_from_chapters,
    tracks_from_metadata,
    untimed_songs,
)


def test_parses_common_description_tracklist():
    text = "\n".join([
        "Enjoy the full jukebox!",
        "00:00 Tujhe Dekha To",
        "05:03 Mere Khwabon Mein",
        "10:21 - Ho Gaya Hai Tujhko",
        "1:02:03 Zara Sa Jhoom Loon Main",
        "Subscribe for more",
    ])
    entries = parse_timestamps(text, duration=4000)
    assert entries == [
        (0.0, "Tujhe Dekha To"),
        (303.0, "Mere Khwabon Mein"),
        (621.0, "Ho Gaya Hai Tujhko"),
        (3723.0, "Zara Sa Jhoom Loon Main"),
    ]


def test_parses_numbered_title_first_and_ranges():
    text = "1. Pehla Nasha - 0:00\n2) Chura Ke Dil Mera 4:50\n[09:41 - 14:00] Kuch Kuch Hota Hai"
    entries = parse_timestamps(text, duration=900)
    assert [e[1] for e in entries] == ["Pehla Nasha", "Chura Ke Dil Mera", "Kuch Kuch Hota Hai"]
    assert [e[0] for e in entries] == [0, 290, 581]


def test_rejects_non_tracklist_timestamps():
    assert parse_timestamps("Watch at 3:20 for the best part", 600) == []
    # not increasing
    assert parse_timestamps("05:00 A\n01:00 B", 600) == []
    # beyond the end of the video
    assert parse_timestamps("00:00 A\n12:00 B", 600) == []
    # first timestamp far from the start: prose, not a tracklist
    assert parse_timestamps("40:00 A\n45:00 B", 3600) == []


def test_clean_title_strips_upload_noise():
    assert clean_title("Pehla Nasha (Official Video) | Jo Jeeta Wohi Sikandar") == "Pehla Nasha"
    assert clean_title("Tum Hi Ho - Full Song") == "Tum Hi Ho"
    assert clean_title("Chaiyya Chaiyya [Lyrical]") == "Chaiyya Chaiyya"


def test_chapters_take_priority():
    info = {
        "duration": 600,
        "chapters": [
            {"start_time": 0, "end_time": 300, "title": "Song A"},
            {"start_time": 300, "end_time": 600, "title": "Song B"},
        ],
        "description": "00:00 Wrong\n02:00 Also wrong",
    }
    tracks = tracks_from_metadata(info, "vid")
    assert [t["title"] for t in tracks] == ["Song A", "Song B"]
    assert tracks[0]["origin"] == "chapters"
    assert tracks[1]["start"] == 300 and tracks[1]["end"] == 600


def test_single_chapter_is_not_a_tracklist():
    assert tracks_from_chapters([{"start_time": 0, "end_time": 10, "title": "x"}], 10, "v") == []


def test_falls_back_to_comment_with_most_timestamps():
    info = {
        "duration": 900,
        "description": "Great songs",
        "comments": [
            {"text": "0:00 A\n3:00 B"},
            {"text": "0:00 One\n3:00 Two\n6:00 Three\n9:30 Four"},
        ],
    }
    tracks = tracks_from_metadata(info, "vid")
    assert [t["title"] for t in tracks] == ["One", "Two", "Three", "Four"]
    assert tracks[-1]["end"] == 900
    assert all(t["origin"] == "comment" for t in tracks)


def test_classify_singer_collections():
    c = classify_collection("Udit Narayan Superhit Songs | 90s Hits | Audio Jukebox", 20)
    assert c["type"] == "artist" and c["artist"] == "Udit Narayan"
    c = classify_collection("Best of Kumar Sanu | Romantic Songs", 15)
    assert c["type"] == "artist" and c["artist"] == "Kumar Sanu"
    c = classify_collection("Arijit Singh Top Hits Collection 2024", 12)
    assert c["type"] == "artist" and c["artist"] == "Arijit Singh"


def test_classify_movie_albums():
    c = classify_collection("Dilwale Dulhania Le Jayenge (1995) | Full Album | Shah Rukh Khan", 7)
    assert c["type"] == "album" and c["album"] == "Dilwale Dulhania Le Jayenge" and c["year"] == "1995"
    c = classify_collection("Kuch Kuch Hota Hai Audio Jukebox", 8)
    assert c["type"] == "album" and c["album"] == "Kuch Kuch Hota Hai"


def test_generic_titles_become_collections():
    c = classify_collection("90s Bollywood Romantic Hits | Nonstop Jukebox", 30)
    assert c["type"] == "collection"
    assert classify_collection("Some Song", 1)["type"] == "single"


def test_short_segments_are_flagged_for_review():
    tracks = [
        make_track(title="Intro", start=0, end=12, origin="chapters", source_id="s"),
        make_track(title="Song", start=12, end=300, origin="chapters", source_id="s"),
        make_track(title="Short single", start=0, end=30, origin="playlist", source_id="p"),
    ]
    flag_short_tracks(tracks)
    assert [t["confidence"] for t in tracks] == [0.5, 0.95, 1.0]


def test_format_ts():
    assert format_ts(65) == "1:05"
    assert format_ts(3723) == "1:02:03"


PARTLY_TIMED = """Songs included in this Jukebox are :-

1.Song : Sochenge Tumhe Pyaar - 00:00
Singer : Kumar Sanu
Music : Nadeem, Shravan
Title : Deewana - Hindi

2.Song : Bahut Pyaar Karte Hai - Female - 06:03
Singer : Anuradha Paudwal
Title : Saajan - Hindi

3.Song : Kore Kore Sapne - 10:25
Singers : Kumar Sanu & Anuradha Paudwal
Title : Sooryavansham

4.Song : Humsafar Milti Hai Manzil -
Singer : Anuradha Paudwal
Title : Insaaf

5.Song : Tere Dard Se Dil
Singer : Kumar Sanu
Title : Deewana - Hindi
"""


def test_numbered_blocks_give_clean_titles_and_singers():
    tracks = tracks_from_metadata({"duration": 3000, "description": PARTLY_TIMED}, "s")
    assert [t["title"] for t in tracks] == ["Sochenge Tumhe Pyaar", "Bahut Pyaar Karte Hai - Female", "Kore Kore Sapne"]
    assert [t["artist"] for t in tracks] == ["Kumar Sanu", "Anuradha Paudwal", "Kumar Sanu, Anuradha Paudwal"]


def test_songs_listed_without_times_after_the_timed_ones():
    tracks = tracks_from_metadata({"duration": 3000, "description": PARTLY_TIMED}, "s")
    assert untimed_songs(PARTLY_TIMED, tracks) == [
        {"title": "Humsafar Milti Hai Manzil", "singer": "Anuradha Paudwal"},
        {"title": "Tere Dard Se Dil", "singer": "Kumar Sanu"},
    ]
    assert listed_films(PARTLY_TIMED) == {"deewana", "saajan", "sooryavansham", "insaaf"}
    fully_timed = "1. A 0:00\n2. B 4:00\n3. C 8:00"
    assert untimed_songs(fully_timed, tracks_from_metadata({"duration": 900, "description": fully_timed}, "s")) == []


def test_numbered_songs_needs_a_run_from_one():
    assert numbered_songs("2. Not a list\n3. Still not") == []
    assert [s["title"] for s in numbered_songs("1.Careless Whisper\n2.Fast Car\n3.Drive\n7. Other")] == [
        "Careless Whisper", "Fast Car", "Drive",
    ]


def test_numbers_without_a_space_are_dropped_from_titles():
    assert [t for _, t in parse_timestamps("1.Careless Whisper 0:00\n2.Fast Car 4:00", 600)] == ["Careless Whisper", "Fast Car"]
    assert [t for _, t in parse_timestamps("0:00 99 Red Balloons\n4:00 1999", 600)] == ["99 Red Balloons", "1999"]


def test_very_long_segments_are_flagged_in_a_collection():
    tracks = [
        make_track(title="A", start=0, end=300, origin="description", source_id="s"),
        make_track(title="B", start=300, end=7000, origin="description", source_id="s"),
    ]
    flag_short_tracks(tracks)
    assert [t["confidence"] for t in tracks] == [0.9, 0.5]


# A Saregama jukebox writes three hours of songs without hours: each hour starts over at 00:xx.
_WRAPPED = """Listen to your choice of song here:
Tujhe Dekha To 00:06
Pehla Nasha 05:05
Ek Ladki Ko Dekha 09:54
Jaadu Teri Nazar 14:34
Ho Gaya Hai Tujhko To Pyar Sajna 19:15
Pehla Pehla Pyar 24:01
Kaho Naa Pyar Hai(Happy) 29:22
Tu Mile Dil Khile - Kumar Sanu 36:24
Ruk Ja O Dil Deewane 42:36
Mere Khwabon Mein 47:47
Na Tum Jano Na Hum 52:03
Gali Mein Chand(Happy) 58:27
Saat Samundar Paar( Happy ) 03:36
Jab Se Tumko Dekha 10:13
Gawah Hai Chand Tare 15:26
Kuchh Na Kaho(Happy) 21:42
Ab Tere Dil Mein To 27:48
Mehndi Laga Ke Rakhna 36:09
Zara Sa Jhoom Loon Main 40:56
Mere Mehboob Mere Sanam 46:50
Ek Pal Ka Jeena 53:49
Mera Chand Mujhe Aaya Hai Nazar 00:27
Jooma Chumma De De 06:18
Chand Sitare 14:39
Aa Ab Laut Chalen 21:17
Aawaz Do Humko(Happy) 26:57
Aap Ka Aana Dil Dhadkana 32:55
Meri Sanson Mein 39:01
Maye Ni Maye 46:40
Didi Tera Devar Deewana 51:02
"""


def test_tracklist_without_hours_that_restarts_every_hour():
    entries = parse_timestamps(_WRAPPED, duration=10792)
    assert len(entries) == 30
    assert [format_ts(entries[i][0]) for i in (0, 11, 12, 20, 21, 29)] == [
        "0:06", "58:27", "1:03:36", "1:53:49", "2:00:27", "2:51:02"]
    assert entries[12][1] == "Saat Samundar Paar(Happy)"


def test_restart_needs_believable_song_lengths():
    # Going back is a typo, not a new hour, when that would make a song over 15 minutes.
    assert parse_timestamps("00:00 A\n30:00 B\n10:00 C", 7200) == []
    # A list that names hours is never re-read.
    assert parse_timestamps("0:00:00 A\n0:50:00 B\n0:05:00 C", 7200) == []


def test_restarting_description_beats_the_chapters_sorted_from_it():
    # yt-dlp sorts such a description into chapters, mixing the hours together.
    sorted_chapters = sorted(
        [{"title": t, "start_time": float(s)} for s, t in [(6, "Tujhe Dekha To"), (27, "Mera Chand"), (216, "Saat Samundar Paar"),
                                                         (305, "Pehla Nasha"), (3062, "Didi"), (3229, "Ek Pal"), (3507, "Gali")]],
        key=lambda c: c["start_time"],
    )
    tracks = tracks_from_metadata({"duration": 10792, "description": _WRAPPED, "chapters": sorted_chapters}, "s")
    assert tracks[0]["origin"] == "description"
    assert tracks[-1]["title"] == "Didi Tera Devar Deewana"
    assert tracks[-1]["end"] - tracks[-1]["start"] < 15 * 60


def test_untitled_chapter_and_cut_off_brackets():
    tracks = tracks_from_chapters(
        [{"title": "<Untitled Chapter 1>", "start_time": 0}, {"title": "Kaho Naa Pyar Hai(Happy)", "start_time": 7}], 300, "s"
    )
    assert [t["title"] for t in tracks] == ["Intro", "Kaho Naa Pyar Hai(Happy)"]
    assert clean_title("Kuchh Na Kaho(Happy") == "Kuchh Na Kaho(Happy)"
