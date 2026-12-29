

def test_traversal_paths_not_mapped():
    from shared_lib.prefix_path_map import map_plex_to_stash, parse_prefix_mappings
    m = parse_prefix_mappings('/plex=>/stash')
    assert map_plex_to_stash('/plex/../etc/passwd', m) == '/plex/../etc/passwd'
    assert parse_prefix_mappings('/plex/..=>/stash') == []
