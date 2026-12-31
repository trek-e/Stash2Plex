/*
 * Stash2Plex settings window.
 *
 * Adds a "Settings" button beside Stash2Plex in Settings > Plugins. It opens a
 * window that groups the plugin's settings into tabs, signs in to Plex to pick
 * a server, lists the server's libraries to choose from, and works out the
 * path map by finding Plex's files in Stash.
 *
 * Settings are saved through Stash's own settings store (the same one the
 * plain list uses), so the two never overwrite each other. Plex sign-in runs
 * in the browser against plex.tv; everything that talks to the Plex server
 * goes through the plugin (runPluginOperation), so it is tested from where
 * Stash runs, which is where syncing happens.
 *
 * Plain JavaScript with React.createElement: Stash loads plugin files as they
 * are, without a build step.
 */
(function () {
  'use strict';

  var api = window.PluginApi;
  // Needs the plugin API of recent Stash versions (written against v0.32);
  // without it the plain list of settings is all there is.
  if (!api || !api.React || !api.patch || !api.hooks || !api.hooks.useSettings) return;

  var PLUGIN_ID = 'Stash2Plex';
  var React = api.React;
  var h = React.createElement;
  var useState = React.useState;
  var useEffect = React.useEffect;
  var useRef = React.useRef;
  var B = api.libraries.Bootstrap;

  // ---------------------------------------------------------------------------
  // Layout of the settings
  // ---------------------------------------------------------------------------

  // Tabs and the settings on them, in order. Settings this version of the
  // plugin doesn't have are skipped; settings not listed go under Advanced.
  var TABS = [
    { key: 'plex', title: 'Plex', fields: ['plex_url', 'plex_token', 'plex_library', 'plex_unmatched_path_map'] },
    {
      key: 'sync', title: 'What to sync', fields: [
        'sync_master', 'sync_studio', 'sync_summary', 'sync_tagline', 'sync_date',
        'sync_performers', 'performer_photos', 'performer_disambiguation', 'sync_tags', 'max_tags', 'sync_director', 'sync_poster', 'poster_style',
        'poster_backdrop_visibility', 'sync_background', 'preserve_plex_edits']
    },
    {
      key: 'collections', title: 'Collections', fields: [
        'sync_collection', 'collection_site_prefix', 'collection_network',
        'collection_network_prefix', 'collection_details', 'collection_text_posters',
        'collection_sort_ignore_prefix']
    },
    {
      key: 'matching', title: 'Matching', fields: [
        'strict_matching', 'full_path_matching', 'skip_not_found', 'trigger_plex_scan']
    },
    { key: 'reconcile', title: 'Reconcile', fields: ['reconcile_interval', 'reconcile_scope', 'reconcile_missing'] },
    {
      key: 'advanced', title: 'Advanced', fields: [
        'enabled', 'stash_url', 'stash_api_key', 'max_retries', 'poll_interval',
        'connect_timeout', 'read_timeout', 'job_delay_ms', 'db_maintenance_interval_days', 'show_sync_buttons', 'debug_logging',
        'obfuscate_paths']
    },
  ];

  // A setting greyed out while the one it depends on is off, or (given as
  // { name, value }) while that one isn't set to value. unset is what an
  // empty setting means.
  var DEPENDS_ON = {
    poster_backdrop_visibility: { name: 'poster_style', value: 'fit', unset: 'fit' },
    sync_studio: 'sync_master', sync_summary: 'sync_master', sync_tagline: 'sync_master',
    sync_date: 'sync_master', sync_performers: 'sync_master', sync_tags: 'sync_master',
    sync_director: 'sync_master', sync_poster: 'sync_master', sync_background: 'sync_master', sync_collection: 'sync_master',
    max_tags: 'sync_tags', poster_style: 'sync_poster', performer_photos: 'sync_performers',
    performer_disambiguation: 'sync_performers',
    collection_site_prefix: 'sync_collection', collection_network: 'sync_collection',
    collection_network_prefix: 'collection_network', collection_details: 'sync_collection',
    collection_text_posters: 'collection_details', collection_sort_ignore_prefix: 'sync_collection',
  };

  var SECRET = { plex_token: true, stash_api_key: true };

  // Number settings shown as a slider. fallback is shown while the setting is
  // empty and the plugin hasn't said its default.
  var SLIDERS = {
    poster_backdrop_visibility: { min: 0, max: 100, step: 1, unit: '%', fallback: 25 },
  };

  // Used until the plugin answers with its own (for example while its Python
  // packages are still being installed).
  var FALLBACK_CHOICES = {
    reconcile_interval: ['never', 'hourly', 'daily', 'weekly'],
    reconcile_scope: ['all', '24h', '7days'],
    poster_style: ['fit', 'crop'],
    performer_photos: ['auto', 'stash-box', 'off'],
  };

  // The plugin's defaults for settings that others depend on, used only when
  // the plugin can't be asked for its own (so an unsaved switch that is on by
  // default doesn't show as off and grey out the settings under it).
  var FALLBACK_DEFAULTS = {
    enabled: true, sync_master: true, sync_studio: true, sync_summary: true, sync_tagline: true,
    sync_date: true, sync_performers: true, sync_tags: true, sync_director: false, sync_poster: true,
    sync_background: true, sync_collection: true, collection_details: true,
    collection_network: false, performer_disambiguation: false, preserve_plex_edits: false, strict_matching: true,
    poster_style: 'fit', poster_backdrop_visibility: 25, performer_photos: 'auto',
    show_sync_buttons: true,
  };

  // ---------------------------------------------------------------------------
  // Talking to Stash, the plugin and plex.tv
  // ---------------------------------------------------------------------------

  function graphql(query, variables) {
    return fetch(new URL('graphql', document.baseURI).toString(), {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ query: query, variables: variables || {} }),
    })
      .then(function (r) { return r.json(); })
      .then(function (body) {
        if (body.errors && body.errors.length) throw new Error(body.errors[0].message);
        return body.data;
      });
  }

  // Starts the plugin as a background job (shown in Stash's job list).
  function runTask(description, args) {
    return graphql(
      'mutation ($id: ID!, $desc: String, $args: Map) {' +
      ' runPluginTask(plugin_id: $id, description: $desc, args_map: $args) }',
      { id: PLUGIN_ID, desc: description, args: args }
    ).then(function (data) { return data.runPluginTask; });
  }

  // Runs one of plex/settings_ops.py's operations in the plugin.
  function runOp(op, args) {
    var input = Object.assign({}, args || {}, { settings_op: op });
    return graphql(
      'mutation ($id: ID!, $args: Map) { runPluginOperation(plugin_id: $id, args: $args) }',
      { id: PLUGIN_ID, args: input }
    ).then(function (data) { return data.runPluginOperation; });
  }

  function clientId() {
    var key = 'stash2plex.plexClientId';
    var id = window.localStorage.getItem(key);
    if (!id) {
      id = window.crypto && window.crypto.randomUUID
        ? window.crypto.randomUUID()
        : 'stash2plex-' + Date.now() + '-' + Math.random().toString(36).slice(2);
      window.localStorage.setItem(key, id);
    }
    return id;
  }

  function plexHeaders(token) {
    var headers = {
      Accept: 'application/json',
      'X-Plex-Product': 'Stash2Plex',
      'X-Plex-Client-Identifier': clientId(),
    };
    if (token) headers['X-Plex-Token'] = token;
    return headers;
  }

  function sleep(ms) { return new Promise(function (resolve) { setTimeout(resolve, ms); }); }

  // Plex's PIN sign-in: the user approves in a plex.tv window, and we poll the
  // PIN until it carries a token. The window must be opened by the click
  // itself (pop-up blockers), so the caller opens it and passes it in.
  function plexSignIn(popup, isCancelled) {
    var pin;
    return fetch('https://plex.tv/api/v2/pins?strong=true', { method: 'POST', headers: plexHeaders() })
      .then(function (r) {
        if (!r.ok) throw new Error('plex.tv answered ' + r.status);
        return r.json();
      })
      .then(function (p) {
        pin = p;
        var params = [
          ['clientID', clientId()], ['code', pin.code], ['context[device][product]', 'Stash2Plex'],
        ].map(function (kv) { return encodeURIComponent(kv[0]) + '=' + encodeURIComponent(kv[1]); }).join('&');
        popup.location.href = 'https://app.plex.tv/auth/#!?' + params;
        var deadline = Date.now() + 5 * 60 * 1000;

        function check() {
          return fetch('https://plex.tv/api/v2/pins/' + pin.id, { headers: plexHeaders() })
            .then(function (r) { return r.ok ? r.json() : {}; })
            .then(function (p) { return p.authToken || null; });
        }

        function poll() {
          if (isCancelled()) throw new Error('Sign-in cancelled');
          if (Date.now() > deadline) throw new Error('Sign-in timed out');
          var closed = popup.closed;
          return check().then(function (token) {
            if (token) {
              try { popup.close(); } catch (e) { /* already closed */ }
              return token;
            }
            if (closed) throw new Error('The Plex window was closed before signing in');
            return sleep(1500).then(poll);
          });
        }
        return sleep(1500).then(poll);
      });
  }

  function plexServers(token) {
    return fetch('https://plex.tv/api/v2/resources?includeHttps=1&includeRelay=1', { headers: plexHeaders(token) })
      .then(function (r) {
        if (!r.ok) throw new Error('plex.tv answered ' + r.status);
        return r.json();
      })
      .then(function (resources) {
        return resources
          .filter(function (r) { return (r.provides || '').split(',').indexOf('server') >= 0; })
          .sort(function (a, b) { return (b.owned ? 1 : 0) - (a.owned ? 1 : 0) || a.name.localeCompare(b.name); });
      });
  }

  // A server's addresses, best first: local, then remote, then Plex's relay.
  // Local servers also get a plain http:// address, which needs no
  // certificate and is what most setups use.
  function serverUrls(server) {
    var rank = function (c) { return c.relay ? 2 : c.local ? 0 : 1; };
    var urls = [];
    (server.connections || []).slice()
      .sort(function (a, b) { return rank(a) - rank(b); })
      .forEach(function (c) {
        if (c.local && !c.relay && !c.IPv6 && c.address) {
          urls.push({ url: 'http://' + c.address + ':' + c.port, local: true, relay: false });
        }
        if (c.uri) urls.push({ url: c.uri, local: !!c.local, relay: !!c.relay });
      });
    var seen = {};
    return urls.filter(function (u) { return seen[u.url] ? false : (seen[u.url] = true); });
  }

  function splitList(value) {
    return String(value || '').split(',').map(function (s) { return s.trim(); }).filter(Boolean);
  }

  function splitRules(value) {
    return String(value || '').split(';').map(function (s) { return s.trim(); }).filter(Boolean);
  }

  // "· /first/folder" or "· /first/folder (+3 more)"; the full list is in the tooltip.
  function folderSummary(locations) {
    if (!locations.length) return '';
    var more = locations.length - 1;
    return ' · ' + locations[0] + (more ? ' (+' + more + ' more)' : '');
  }

  function errorText(e) { return (e && e.message) || String(e); }

  // ---------------------------------------------------------------------------
  // Small pieces
  // ---------------------------------------------------------------------------

  function Help(props) {
    return props.children ? h('small', { className: 'form-text text-muted' }, props.children) : null;
  }

  function Status(props) {
    if (props.busy) return h('span', { className: 's2p-status' }, h(B.Spinner, { animation: 'border', size: 'sm' }), ' ', props.busy);
    if (props.error) return h('span', { className: 's2p-status text-danger' }, props.error);
    if (props.ok) return h('span', { className: 's2p-status text-success' }, props.ok);
    return null;
  }

  function Field(props) {
    var def = props.def;
    var label = def.display_name || def.name;
    var id = 's2p-field-' + def.name;
    var value = props.value;

    if (def.type === 'BOOLEAN') {
      return h(B.Form.Group, { className: 's2p-field' },
        h(B.Form.Check, {
          type: 'switch', id: id, label: label, checked: !!value, disabled: props.disabled,
          onChange: function (e) { props.onChange(e.target.checked); },
        }),
        h(Help, null, def.description));
    }

    var control;
    if (props.choices) {
      // A saved value this list doesn't know stays selectable, so opening the
      // window and saving never changes it behind the user's back.
      var options = props.choices.slice();
      if (value != null && value !== '' && options.indexOf(String(value)) < 0) options.unshift(String(value));
      control = h(B.Form.Control, {
        as: 'select', id: id, value: value == null ? '' : String(value), disabled: props.disabled,
        onChange: function (e) { props.onChange(e.target.value); },
      }, options.map(function (c) { return h('option', { key: c, value: c }, c); }));
    } else if (SLIDERS[def.name]) {
      control = h(Slider, { id: id, spec: SLIDERS[def.name], value: value, disabled: props.disabled, onChange: props.onChange });
    } else if (def.type === 'NUMBER') {
      control = h(NumberInput, { id: id, value: value, disabled: props.disabled, onChange: props.onChange });
    } else {
      control = h(SecretAwareInput, {
        id: id, secret: !!SECRET[def.name], value: value == null ? '' : String(value),
        disabled: props.disabled, onChange: props.onChange,
      });
    }

    return h(B.Form.Group, { className: 's2p-field' },
      h(B.Form.Label, { htmlFor: id }, label),
      control,
      props.extra || null,
      h(Help, null, def.description));
  }

  // Keeps what is typed, so the box can be emptied to type a new number; the
  // setting changes only on a valid number, and leaving the box puts the last
  // valid one back.
  function NumberInput(props) {
    var shown = props.value == null ? '' : String(props.value);
    var text = useState(shown);
    var editing = useRef(false);
    useEffect(function () { if (!editing.current) text[1](shown); }, [shown]);
    return h(B.Form.Control, {
      type: 'number', id: props.id, value: text[0], disabled: props.disabled,
      onFocus: function () { editing.current = true; },
      onChange: function (e) {
        text[1](e.target.value);
        var n = Number(e.target.value);
        if (e.target.value.trim() !== '' && !isNaN(n)) props.onChange(n);
      },
      onBlur: function () { editing.current = false; text[1](shown); },
    });
  }

  // Reads a number the way the plugin does: '30%' and ' 30 ' are 30.
  function sliderNumber(value, spec) {
    var n = typeof value === 'number' ? value : Number(String(value == null ? '' : value).trim().replace(/%+$/, ''));
    if (value == null || value === '' || typeof value === 'boolean' || isNaN(n)) return spec.fallback;
    return Math.round(Math.min(spec.max, Math.max(spec.min, n)));
  }

  function Slider(props) {
    var spec = props.spec;
    var n = sliderNumber(props.value, spec);
    return h('div', { className: 's2p-slider' },
      h('input', {
        type: 'range', className: 'custom-range', id: props.id, min: spec.min, max: spec.max,
        step: spec.step, value: n, disabled: props.disabled,
        onChange: function (e) { props.onChange(Number(e.target.value)); },
      }),
      h('span', { className: 's2p-slider-value' }, n + (spec.unit || '')));
  }

  function SecretAwareInput(props) {
    var shown = useState(false);
    var input = h(B.Form.Control, {
      type: props.secret && !shown[0] ? 'password' : 'text', id: props.id, value: props.value,
      disabled: props.disabled, autoComplete: 'off',
      onChange: function (e) { props.onChange(e.target.value); },
    });
    if (!props.secret) return input;
    return h(B.InputGroup, null, input,
      h(B.InputGroup.Append, null,
        h(B.Button, { variant: 'secondary', onClick: function () { shown[1](!shown[0]); } }, shown[0] ? 'Hide' : 'Show')));
  }

  // ---------------------------------------------------------------------------
  // Plex: sign in, pick a server and address
  // ---------------------------------------------------------------------------

  function PlexConnection(props) {
    var url = props.value('plex_url');
    var token = props.value('plex_token');
    var check = useState({});        // {busy, ok, error} for the current address
    var signIn = useState({});       // {busy, error}
    var servers = useState(null);    // servers from plex.tv after signing in
    var serverIdx = useState(0);
    var probes = useState(null);     // probe results for the chosen server's addresses
    var cancelled = useRef(false);
    var probeSeq = useRef(0);        // only the latest server's probe may update the table

    useEffect(function () { return function () { cancelled.current = true; }; }, []);
    useEffect(function () { if (props.onBusy) props.onBusy(!!signIn[0].busy); }, [!!signIn[0].busy]);

    function checkCurrent() {
      if (!url || !token) { check[1]({ error: 'Enter a server address and token, or sign in with Plex.' }); return; }
      check[1]({ busy: 'Checking from Stash…' });
      runOp('probe', { urls: [url], token: token }).then(function (res) {
        var r = res.results[0];
        if (r.ok) check[1]({ ok: 'Stash reaches ' + (r.name || 'the server') + ' (Plex ' + (r.version || '?') + ') in ' + r.ms + ' ms' });
        else check[1]({ error: 'Stash can’t use ' + r.url + ': ' + r.error });
      }).catch(function (e) { check[1]({ error: errorText(e) }); });
    }

    useEffect(function () { if (url && token) checkCurrent(); }, []);  // once, on opening

    function startSignIn() {
      var popup = window.open('', 'stash2plex-plex-auth', 'width=600,height=720');
      if (!popup) { signIn[1]({ error: 'The browser blocked the Plex sign-in window. Allow pop-ups for Stash and try again.' }); return; }
      signIn[1]({ busy: 'Waiting for you to sign in to Plex in the other window…' });
      servers[1](null);
      probes[1](null);
      plexSignIn(popup, function () { return cancelled.current; })
        .then(function (accountToken) {
          signIn[1]({ busy: 'Finding your Plex servers…' });
          return plexServers(accountToken);
        })
        .then(function (list) {
          if (!list.length) throw new Error('This Plex account has no servers.');
          servers[1](list);
          signIn[1]({});
          chooseServer(list, 0);
        })
        .catch(function (e) {
          try { popup.close(); } catch (err) { /* ignore */ }
          signIn[1]({ error: errorText(e) });
        });
    }

    function chooseServer(list, idx) {
      serverIdx[1](idx);
      var server = list[idx];
      var urls = serverUrls(server);
      var seq = ++probeSeq.current;
      probes[1]({ busy: true, server: server, urls: urls, results: {} });
      runOp('probe', { urls: urls.map(function (u) { return u.url; }), token: server.accessToken })
        .then(function (res) {
          if (seq !== probeSeq.current || cancelled.current) return;
          var byUrl = {};
          res.results.forEach(function (r) { byUrl[r.url] = r; });
          var first = urls.filter(function (u) { return byUrl[u.url] && byUrl[u.url].ok; })[0];
          probes[1]({ server: server, urls: urls, results: byUrl, chosen: first ? first.url : null });
        })
        .catch(function (e) {
          if (seq !== probeSeq.current || cancelled.current) return;
          probes[1]({ server: server, urls: urls, results: {}, error: errorText(e) });
        });
    }

    function pickAddress(address) {
      // The server whose addresses are in the table, which is the one probed.
      var server = probes[0].server;
      props.set('plex_url', address);
      props.set('plex_token', server.accessToken);
      var r = probes[0].results[address];
      check[1]({ ok: 'Using ' + server.name + ' at ' + address + (r && r.ms != null ? ' (' + r.ms + ' ms from Stash)' : '') + '. Save to keep it.' });
      props.onServerChosen();
    }

    var serverList = servers[0];
    var probe = probes[0];

    return h('div', { className: 's2p-plex' },
      h('div', { className: 's2p-row' },
        h(B.Button, { variant: 'primary', onClick: startSignIn, disabled: !!signIn[0].busy }, 'Sign in with Plex'),
        h(B.Button, { variant: 'secondary', onClick: checkCurrent, disabled: !!check[0].busy }, 'Check connection'),
        h(Status, check[0])),
      h(Status, signIn[0]),
      serverList ? h('div', { className: 's2p-servers' },
        h(B.Form.Group, null,
          h(B.Form.Label, { htmlFor: 's2p-server' }, 'Server'),
          h(B.Form.Control, {
            as: 'select', id: 's2p-server', value: serverIdx[0],
            onChange: function (e) { chooseServer(serverList, Number(e.target.value)); },
          }, serverList.map(function (s, i) {
            return h('option', { key: s.clientIdentifier, value: i }, s.name + (s.owned ? '' : ' (shared with you)'));
          }))),
        probe ? h('div', null,
          h('div', { className: 's2p-subtitle' }, 'Addresses, as seen from Stash'),
          probe.error ? h('div', { className: 'text-danger' }, probe.error) : null,
          h(B.Table, { size: 'sm', className: 's2p-table' },
            h('tbody', null, probe.urls.map(function (u) {
              var r = probe.results[u.url];
              var state = !r ? (probe.busy ? h(B.Spinner, { animation: 'border', size: 'sm' }) : '–')
                : r.ok ? h('span', { className: 'text-success' }, 'reachable, ' + r.ms + ' ms')
                  : h('span', { className: 'text-muted' }, r.error);
              return h('tr', { key: u.url },
                h('td', null, h('code', null, u.url),
                  u.relay ? h(B.Badge, { variant: 'warning', className: 'ml-2' }, 'relay, slow') : null,
                  !u.relay && !u.local ? h(B.Badge, { variant: 'secondary', className: 'ml-2' }, 'remote') : null),
                h('td', { className: 's2p-nowrap' }, state),
                h('td', { className: 's2p-nowrap text-right' }, r && r.ok ? h(B.Button, {
                  size: 'sm', variant: u.url === probe.chosen ? 'primary' : 'secondary',
                  onClick: function () { pickAddress(u.url); },
                }, 'Use') : null));
            }))),
          !probe.busy && !probe.chosen && !probe.error
            ? h('div', { className: 'text-danger' }, 'Stash can’t reach any of this server’s addresses. If Plex runs elsewhere on your network, enter its address below.')
            : null)
          : null)
        : null);
  }

  // ---------------------------------------------------------------------------
  // Libraries
  // ---------------------------------------------------------------------------

  // Library types the plugin syncs: movie libraries, which include Plex's
  // "Other Videos" libraries. TV libraries are skipped by sync_library.
  var SYNCABLE = { movie: true };

  // "Sync now" beside a library: Sync All for that library alone. The job
  // runs with the saved settings, so it waits until changes are saved, and
  // it is offered only for libraries the worker searches (those ticked, or
  // all of them when none are).
  function SyncLibraryButton(props) {
    var Toast = api.hooks.useToast ? api.hooks.useToast() : null;
    var s = useState(false), busy = s[0], setBusy = s[1];
    var title = props.title;
    function go() {
      if (!window.confirm('Sync every scene in the Plex library "' + title + '" to Plex now?\n\n' +
        'It runs in the background; progress is in the job list and the log.')) return;
      setBusy(true);
      // A list, so a name is never split at a comma.
      runTask('Stash2Plex: sync library ' + title, { mode: 'sync_library', library: [title] })
        .then(function () { if (Toast) Toast.success('Syncing the Plex library "' + title + '". Progress is in the job list and the log.'); })
        .catch(function (e) { if (Toast) Toast.error(e); else window.alert(errorText(e)); })
        .then(function () { setBusy(false); });
    }
    return h(B.Button, {
      size: 'sm', variant: 'link', className: 's2p-sync-library',
      disabled: busy || props.unsaved || props.disabled,
      title: props.disabled ? 'Stash2Plex is turned off (the Enabled setting), so it would do nothing'
        : props.unsaved ? 'Save your changes first: the sync uses the saved settings'
          : 'Queue every scene in this library for Plex',
      onClick: go,
    }, busy ? 'Starting…' : 'Sync now');
  }

  function LibraryPicker(props) {
    var url = props.value('plex_url');
    var token = props.value('plex_token');
    var chosen = splitList(props.value('plex_library'));
    var savedChosen = splitList(props.saved.plex_library);
    var state = useState({});  // {busy, error, libraries}

    function load() {
      if (!url || !token) { state[1]({ error: 'Connect to Plex first.' }); return; }
      state[1]({ busy: 'Loading libraries…' });
      runOp('libraries', { url: url, token: token })
        .then(function (res) { state[1]({ libraries: res.libraries }); })
        .catch(function (e) { state[1]({ error: errorText(e) }); });
    }

    useEffect(function () { if (url && token) load(); }, [props.reloadKey]);

    var libs = state[0].libraries;
    var known = (libs || []).map(function (l) { return l.title.toLowerCase(); });
    var missing = chosen.filter(function (c) { return libs && known.indexOf(c.toLowerCase()) < 0; });

    function toggle(title, on) {
      var next = chosen.filter(function (c) { return c.toLowerCase() !== title.toLowerCase(); });
      if (on) next.push(title);
      props.set('plex_library', next.join(', '));
    }

    return h('div', { className: 's2p-libraries' },
      h('div', { className: 's2p-row' },
        h('div', { className: 's2p-subtitle' }, 'Libraries to sync to'),
        h(B.Button, { size: 'sm', variant: 'secondary', onClick: load, disabled: !!state[0].busy }, libs ? 'Reload' : 'Load'),
        h(Status, { busy: state[0].busy, error: state[0].error })),
      libs ? h('div', { className: 's2p-library-list' },
        libs.map(function (lib) {
          var on = chosen.some(function (c) { return c.toLowerCase() === lib.title.toLowerCase(); });
          var comma = lib.title.indexOf(',') >= 0;
          // Matches the plugin's check, which ignores case.
          var searched = !savedChosen.length || savedChosen.some(function (c) { return c.toLowerCase() === lib.title.toLowerCase(); });
          return h('div', { key: lib.key, className: 's2p-library' },
            h(B.Form.Check, {
              type: 'checkbox', id: 's2p-lib-' + lib.key, checked: on && !comma, disabled: comma,
              onChange: function (e) { toggle(lib.title, e.target.checked); },
              label: h('span', {
                title: comma ? 'This library’s name has a comma, and the library setting is a comma-separated list. Rename the library in Plex to use it here.'
                  : lib.locations.join('\n'),
              }, lib.title, ' ',
                h('small', { className: 'text-muted' }, comma ? 'name has a comma, can’t be chosen' : lib.type + folderSummary(lib.locations))),
            }),
            SYNCABLE[lib.type] && searched
              ? h(SyncLibraryButton, { title: lib.title, unsaved: props.unsaved, disabled: props.saved.enabled === false }) : null);
        })) : null,
      libs && !chosen.length ? h(Help, null, 'None ticked: every library on the server is searched.') : null,
      missing.length ? h('div', { className: 'text-warning' }, 'Not on this server: ' + missing.join(', ')) : null);
  }

  // ---------------------------------------------------------------------------
  // Path map detection
  // ---------------------------------------------------------------------------

  function PathMapDetect(props) {
    var url = props.value('plex_url');
    var token = props.value('plex_token');
    var state = useState({});  // {busy, error, result}

    function detect() {
      if (!url || !token) { state[1]({ error: 'Connect to Plex first.' }); return; }
      state[1]({ busy: 'Looking for Plex files in Stash…' });
      runOp('detect_path_map', { url: url, token: token, libraries: splitList(props.value('plex_library')) })
        .then(function (res) { state[1]({ result: res }); })
        .catch(function (e) { state[1]({ error: errorText(e) }); });
    }

    var current = splitRules(props.value('plex_unmatched_path_map'));
    function add(rule) {
      if (current.some(function (r) { return r.toLowerCase() === rule.toLowerCase(); })) return;
      props.set('plex_unmatched_path_map', current.concat([rule]).join('; '));
    }

    var res = state[0].result;
    return h('div', { className: 's2p-pathmap' },
      h('div', { className: 's2p-row' },
        h(B.Button, { size: 'sm', variant: 'secondary', onClick: detect, disabled: !!state[0].busy }, 'Detect from Plex and Stash'),
        h(Status, { busy: state[0].busy, error: state[0].error })),
      res ? h('div', { className: 's2p-detect' },
        h(Help, null,
          'Looked at ' + res.sampled + ' Plex files: ' + res.same + ' at the same path in Stash, ' +
          res.not_in_stash + ' not found in Stash' + (res.unclear ? ', ' + res.unclear + ' unclear' : '') +
          (res.lookup_failed ? ', ' + res.lookup_failed + ' not looked up because the Stash search failed' : '') + '.'),
        res.rules.length ? h(B.Table, { size: 'sm', className: 's2p-table' }, h('tbody', null,
          res.rules.map(function (r) {
            var have = current.some(function (c) { return c.toLowerCase() === r.rule.toLowerCase(); });
            return h('tr', { key: r.rule },
              h('td', null, h('code', null, r.rule),
                h('div', null, h('small', { className: 'text-muted' }, 'Plex ' + r.example.plex)),
                h('div', null, h('small', { className: 'text-muted' }, 'Stash ' + r.example.stash))),
              h('td', { className: 's2p-nowrap' }, r.count + ' file' + (r.count === 1 ? '' : 's')),
              h('td', { className: 's2p-nowrap text-right' }, have ? h('span', { className: 'text-success' }, 'added')
                : h(B.Button, { size: 'sm', onClick: function () { add(r.rule); } }, 'Add')));
          })))
          : h(Help, null, res.same ? 'Plex and Stash see the same paths: no path map needed.' : 'No rule could be worked out from these files.'))
        : null);
  }

  // ---------------------------------------------------------------------------
  // The window
  // ---------------------------------------------------------------------------

  function SettingsModal(props) {
    var ctx = api.hooks.useSettings();
    var saved = (ctx.plugins && ctx.plugins[PLUGIN_ID]) || {};
    var draftState = useState({});
    var draft = draftState[0];
    var schemaState = useState(null);
    var tabState = useState('plex');
    var libsKey = useState(0);
    var plexBusy = useState(false);

    useEffect(function () {
      runOp('schema').then(schemaState[1]).catch(function (e) {
        schemaState[1]({ defaults: {}, choices: FALLBACK_CHOICES, error: errorText(e) });
      });
    }, []);

    var defaults = (schemaState[0] && schemaState[0].defaults) || {};
    var choices = (schemaState[0] && schemaState[0].choices) || FALLBACK_CHOICES;

    function value(name) {
      if (Object.prototype.hasOwnProperty.call(draft, name)) return draft[name];
      if (saved[name] !== undefined && saved[name] !== null) return saved[name];
      if (Object.prototype.hasOwnProperty.call(defaults, name)) return defaults[name];
      return FALLBACK_DEFAULTS[name];
    }
    function set(name, v) {
      draftState[1](function (d) { var n = Object.assign({}, d); n[name] = v; return n; });
    }
    function disabled(name) {
      var dep = DEPENDS_ON[name];
      var parent = dep && typeof dep === 'object' ? dep.name : dep;
      if (!parent || !props.defs.some(function (d) { return d.name === parent; })) return false;
      var v = value(parent);
      var off;
      if (typeof dep === 'object') {
        // The plugin reads a value it doesn't know (a typo) as the default,
        // so it does here too.
        var s = v == null ? '' : String(v).trim().toLowerCase();
        var known = choices[parent];
        if (!s || (known && known.indexOf(s) < 0)) s = dep.unset;
        off = s !== dep.value;
      } else {
        off = !v;
      }
      return off || disabled(parent);
    }

    var changed = Object.keys(draft).filter(function (k) { return draft[k] !== saved[k]; });

    function save() {
      var next = Object.assign({}, saved);
      changed.forEach(function (k) { next[k] = draft[k]; });
      ctx.savePluginSettings(PLUGIN_ID, next);
      props.onHide();
    }

    var byName = {};
    props.defs.forEach(function (d) { byName[d.name] = d; });
    var listed = {};
    var tabs = TABS.map(function (t) {
      var names = t.fields.filter(function (n) { return byName[n]; });
      names.forEach(function (n) { listed[n] = true; });
      return { key: t.key, title: t.title, names: names };
    });
    var advanced = tabs[tabs.length - 1];
    props.defs.forEach(function (d) { if (!listed[d.name]) advanced.names.push(d.name); });

    function field(name, extra) {
      return h(Field, {
        key: name, def: byName[name], value: value(name), disabled: disabled(name),
        choices: choices[name], extra: extra,
        onChange: function (v) { set(name, v); },
      });
    }

    var common = { value: value, set: set, saved: saved, unsaved: changed.length > 0 };

    function tabBody(t) {
      if (t.key !== 'plex') return t.names.map(function (n) { return field(n); });
      return [
        h(PlexConnection, Object.assign({
          key: 'connection', onBusy: plexBusy[1],
          onServerChosen: function () { libsKey[1](libsKey[0] + 1); },
        }, common)),
        byName.plex_url ? field('plex_url') : null,
        byName.plex_token ? field('plex_token') : null,
        byName.plex_library ? h(LibraryPicker, Object.assign({ key: 'libraries', reloadKey: libsKey[0] }, common)) : null,
        byName.plex_library ? field('plex_library') : null,
        byName.plex_unmatched_path_map ? field('plex_unmatched_path_map', h(PathMapDetect, common)) : null,
      ].concat(t.names.filter(function (n) {
        return ['plex_url', 'plex_token', 'plex_library', 'plex_unmatched_path_map'].indexOf(n) < 0;
      }).map(function (n) { return field(n); }));
    }

    // With unsaved changes or a Plex sign-in under way, a stray click outside
    // the window or Escape must not throw the work away: only the buttons close it.
    var guarded = changed.length > 0 || plexBusy[0];
    var schemaError = schemaState[0] && schemaState[0].error;

    return h(B.Modal, {
      show: true, onHide: props.onHide, size: 'lg', dialogClassName: 's2p-modal', scrollable: true,
      backdrop: guarded ? 'static' : true, keyboard: !guarded,
    },
      h(B.Modal.Header, { closeButton: true }, h(B.Modal.Title, null, 'Stash2Plex settings')),
      h(B.Modal.Body, null, !schemaState[0]
        ? h('div', { className: 'text-center p-4' }, h(B.Spinner, { animation: 'border' }))
        : h(React.Fragment, null, schemaError ? h('div', { className: 'alert alert-warning' },
          'Couldn’t read the plugin’s setting defaults (' + schemaError + '). Settings that were never saved show blank here; ' +
          'the plugin still uses its own defaults for them.') : null,
          h(B.Tabs, { id: 's2p-tabs', activeKey: tabState[0], onSelect: function (k) { tabState[1](k); }, className: 'mb-3' },
          tabs.filter(function (t) { return t.names.length || t.key === 'plex'; }).map(function (t) {
            return h(B.Tab, { key: t.key, eventKey: t.key, title: t.title }, tabBody(t));
          })))),
      h(B.Modal.Footer, null,
        h('span', { className: 'text-muted mr-auto' },
          changed.length ? changed.length + ' unsaved change' + (changed.length === 1 ? '' : 's') : 'No changes'),
        h(B.Button, { variant: 'secondary', onClick: props.onHide }, 'Cancel'),
        h(B.Button, { variant: 'primary', onClick: save, disabled: !changed.length }, 'Save')));
  }

  function SettingsButton(props) {
    var open = useState(false);
    // Clicks inside the window must not reach the plugin row, which would
    // fold or unfold it (React passes portal events up the component tree).
    return h('span', { className: 's2p-launch', onClick: function (e) { e.stopPropagation(); } },
      h(B.Button, { variant: 'secondary', size: 'sm', onClick: function () { open[1](true); } }, 'Settings'),
      open[0] ? h(SettingsModal, { defs: props.defs, onHide: function () { open[1](false); } }) : null);
  }

  // The plain list of every setting, folded away behind a button.
  function PlainSettings(props) {
    var shown = useState(false);
    return h('div', { className: 's2p-plain' },
      h('div', { className: 'setting' },
        h('div', null,
          h('h3', null, 'All settings as a list'),
          h('div', { className: 'sub-heading' }, 'The Settings button beside Stash2Plex groups these, signs in to Plex and lists your libraries.')),
        h('div', null, h(B.Button, { variant: 'secondary', size: 'sm', onClick: function () { shown[1](!shown[0]); } }, shown[0] ? 'Hide' : 'Show'))),
      h('div', { style: { display: shown[0] ? '' : 'none' } }, props.children));
  }

  // ---------------------------------------------------------------------------
  // Hooking into Settings > Plugins
  // ---------------------------------------------------------------------------

  function isOurs(element) {
    return element && element.props && element.props.pluginID === PLUGIN_ID && Array.isArray(element.props.settings);
  }

  // Each plugin is a SettingGroup whose children include its PluginSettings;
  // ours gets the button beside the Enable button.
  api.patch.before('SettingGroup', function () {
    var args = Array.prototype.slice.call(arguments);
    var props = args[0];
    if (!props) return args;
    var ours = React.Children.toArray(props.children).filter(isOurs)[0];
    if (!ours) return args;
    args[0] = Object.assign({}, props, {
      topLevel: h(React.Fragment, null, h(SettingsButton, { defs: ours.props.settings }), props.topLevel),
    });
    return args;
  });

  api.patch.instead('PluginSettings', function () {
    var args = Array.prototype.slice.call(arguments);
    var next = args.pop();
    var props = args[0] || {};
    // The original is always rendered (its hooks must run every time); for
    // Stash2Plex it is just folded away.
    var original = next.apply(null, args);
    if (props.pluginID !== PLUGIN_ID) return original;
    return h(PlainSettings, null, original);
  });
})();
