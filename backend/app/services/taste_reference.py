"""Reference tags used to centre tag embeddings.

Averaging many tag embeddings drifts toward one shared "generic movie tag" direction, so
every pair of films ends up looking 0.6-0.8 similar (embedding anisotropy). Subtracting the
mean embedding of a broad, fixed set of tags removes that shared direction and restores
contrast: sci-fi vs. romance drops to about 0, sci-fi vs. sci-fi stays high.

The lists are fixed (not taken from the user's data) so vectors, and the map, stay the same
between requests.
"""

REFERENCE_KEYWORDS = """
based on true story|murder|revenge|friendship|love|dystopia|superhero|biography|high school|coming of age|
serial killer|time travel|alien|zombie|vampire|magic|dragon|space|robot|artificial intelligence|
post-apocalyptic future|world war ii|heist|detective|police|gangster|mafia|drug dealer|prison|escape|survival|
kidnapping|spy|assassin|martial arts|sports|boxing|music|musical|dance|family|father son relationship|
mother daughter relationship|wedding|divorce|romance|romantic comedy|christmas|small town|new york city|road trip|
island|school|teenager|children|dog|animal|monster|ghost|haunted house|demon|witch|slasher|psychological thriller|
conspiracy|politics|war|soldier|historical|medieval|king|princess|fairy tale|anime|based on manga|talking animal|
parody|satire|dark comedy|nature|corruption|journalism|lawyer|courtroom|hospital|grief|loneliness|addiction|lgbt|
racism|slavery|immigration|poverty|business|hacker|virtual reality|video game|car chase|explosion|cowboy|pirate|
treasure|jungle|winter|dream|memory|twist ending|parallel world|superpower|cyberpunk|spaceship|planet|astronaut|
scientist|virus|apocalypse|religion|cult|artist|writer|hollywood|chef|food|fashion|bank robbery|con artist|neighbor|
office|teacher|orphan|pregnancy|old age|death|illness|sister|brother|marriage|betrayal|money|car|ocean|underwater|
mountain|city|village|farm|horse|crime|investigation|suspense|nightmare|curse|prophecy|chosen one|rebellion|
kingdom|terrorism|bomb|hostage|cia|fbi|undercover|robbery|thief|ninja|samurai|sword|battle|army|navy|pilot|
airplane|train|ship|submarine|desert|paris, france|london, england|japan|india|mexico|africa|rome|greek mythology|
norse mythology|god|angel|devil|hell|afterlife|reincarnation|clone|mutant|experiment|laboratory|technology|
internet|social media|celebrity|fame|singer|band|rock and roll|hip-hop|jazz|ballet|painting|photography|book|
library|museum|university|student|bullying|first love|unrequited love|love triangle|breakup|loss|tragedy|hope|
redemption|identity|self-discovery|mental illness|psychopath|obsession|jealousy|greed|power|violence|gore|blood|
torture|cannibal|shark|dinosaur|insect|spider|snake|bear|wolf|werewolf|mummy|comic book|villain|anti-hero|
vigilante|sheriff|outlaw|bounty hunter|western
"""

REFERENCE_GENRES = """
action|adventure|animation|comedy|crime|documentary|drama|family|fantasy|history|horror|music|mystery|romance|
science fiction|tv movie|thriller|war|western|action & adventure|kids|news|reality|sci-fi & fantasy|soap|talk|
war & politics
"""


def _split(text: str) -> list[str]:
    return list(dict.fromkeys(t.strip() for t in text.replace("\n", "").split("|") if t.strip()))


KEYWORDS = _split(REFERENCE_KEYWORDS)
GENRES = _split(REFERENCE_GENRES)
