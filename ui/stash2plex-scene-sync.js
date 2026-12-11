/*
 * Stash2Plex "Sync to Plex" buttons.
 *
 * - On a scene's page: a button in the toolbar (beside Organized and the
 *   "..." menu) that syncs that scene to Plex.
 * - In any scene list (Scenes, or a performer's, studio's or tag's scenes):
 *   while scenes are selected, a "Sync N to Plex" button in the corner.
 *
 * Both start the plugin as a background job (runPluginTask with mode
 * sync_scenes), so it shows in Stash's job list like the plugin's own tasks.
 * The job queues the scenes for Plex without the "already synced" check (the
 * user asked for them by hand) and processes the queue.
 *
 * Both are hidden while the plugin setting show_sync_buttons is saved as off
 * (never saved counts as on).
 *
 * Plain JavaScript with React.createElement: Stash loads plugin files as they
 * are, without a build step.
 */
(function () {
  'use strict';

  var api = window.PluginApi;
  // Written against the plugin API of Stash v0.32; without it there are no buttons.
  if (!api || !api.React || !api.patch || !api.hooks || !api.hooks.useToast) return;

  var PLUGIN_ID = 'Stash2Plex';
  var React = api.React;
  var h = React.createElement;
  var useState = React.useState;
  var B = api.libraries.Bootstrap;
  var FA = api.libraries.ReactFontAwesome;
  var solid = api.libraries.FontAwesomeSolid || {};
  var SYNC_ICON = solid.faRotate || solid.faSyncAlt || solid.faSync;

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

  // ---------------------------------------------------------------------------
  // The show_sync_buttons setting
  // ---------------------------------------------------------------------------

  var SETTING = 'show_sync_buttons';

  // On unless saved as off.
  function buttonsOn(configuration) {
    var plugins = configuration && configuration.plugins;
    var mine = plugins && plugins[PLUGIN_ID];
    var value = mine ? mine[SETTING] : undefined;
    return !(value === false || value === 'false');
  }

  var StashService = api.utils && api.utils.StashService;
  var useConfiguration = StashService && StashService.useConfiguration;

  // Without Stash's configuration hook: ask once, and tell the buttons.
  var fetchState = 'idle'; // then 'loading', then 'done'
  var fetchedOn = false;
  var listeners = [];
  function fetchSetting() {
    if (fetchState !== 'idle') return;
    fetchState = 'loading';
    graphql('query { configuration { plugins(include: ["' + PLUGIN_ID + '"]) } }')
      .then(function (data) { fetchedOn = buttonsOn(data && data.configuration); })
      .catch(function () { fetchedOn = true; }) // can't tell: the default is on
      .then(function () {
        fetchState = 'done';
        listeners.slice().forEach(function (fn) { fn(fetchedOn); });
      });
  }

  // Whether to show the buttons. Uses Stash's cached configuration where it
  // can, so switching the setting takes effect without reloading the page.
  function useButtonsOn() {
    if (useConfiguration) {
      var q = useConfiguration();
      if (!q || !q.data) return false; // still loading: don't flash the buttons
      return buttonsOn(q.data.configuration);
    }
    var s = useState(fetchState === 'done' ? fetchedOn : false);
    React.useEffect(function () {
      listeners.push(s[1]);
      fetchSetting();
      return function () { listeners = listeners.filter(function (fn) { return fn !== s[1]; }); };
    }, []);
    return s[0];
  }

  function describe(ids) {
    return ids.length === 1
      ? 'Stash2Plex: sync scene ' + ids[0] + ' to Plex'
      : 'Stash2Plex: sync ' + ids.length + ' scenes to Plex';
  }

  // Starts the plugin as a background job for these scenes.
  function startSync(ids) {
    return graphql(
      'mutation ($id: ID!, $desc: String, $args: Map) {' +
      ' runPluginTask(plugin_id: $id, description: $desc, args_map: $args) }',
      { id: PLUGIN_ID, desc: describe(ids), args: { mode: 'sync_scenes', scene_ids: ids } }
    );
  }

  // Button state plus the click handler shared by both buttons.
  function useSync(ids) {
    var Toast = api.hooks.useToast();
    var s = useState(false), busy = s[0], setBusy = s[1];
    function onClick(e) {
      if (e) e.stopPropagation();
      if (busy || !ids.length) return;
      setBusy(true);
      startSync(ids)
        .then(function () {
          Toast.success(
            (ids.length === 1 ? 'Syncing scene' : 'Syncing ' + ids.length + ' scenes') +
            ' to Plex. Progress is in the job list and the log.'
          );
        })
        .catch(function (err) { Toast.error(err); })
        .then(function () { setBusy(false); });
    }
    return { busy: busy, onClick: onClick };
  }

  function icon(busy) {
    if (!FA || !SYNC_ICON) return null;
    return h(FA.FontAwesomeIcon, { icon: SYNC_ICON, spin: busy, fixedWidth: true });
  }

  // Scene page toolbar button, styled like the other toolbar buttons.
  function SceneSyncButton(props) {
    var on = useButtonsOn();
    var sync = useSync([String(props.sceneId)]);
    if (!on) return null;
    return h(B.Button, {
      variant: 'secondary',
      className: 'minimal s2p-scene-sync',
      title: 'Sync to Plex (Stash2Plex)',
      disabled: sync.busy,
      onClick: sync.onClick,
    }, icon(sync.busy) || 'Plex');
  }

  // Floating button shown while scenes are selected in a list.
  function SelectionSyncBar(props) {
    var on = useButtonsOn();
    var sync = useSync(props.ids);
    var n = props.ids.length;
    if (!on) return null;
    return h('div', { className: 's2p-selection-sync' },
      h(B.Button, {
        variant: 'secondary',
        disabled: sync.busy,
        onClick: sync.onClick,
        title: 'Queue the selected scenes for Plex (Stash2Plex)',
      }, icon(sync.busy), ' Sync ' + n + (n === 1 ? ' scene' : ' scenes') + ' to Plex'));
  }

  // ---------------------------------------------------------------------------
  // Putting the button into the scene page's toolbar
  // ---------------------------------------------------------------------------

  function hasClass(node, name) {
    var cls = node && node.props && node.props.className;
    return typeof cls === 'string' && cls.split(/\s+/).indexOf(name) >= 0;
  }

  // cloneElement with the children spread out, as JSX passes them.
  function withChildren(node, kids) {
    return React.cloneElement.apply(null, [node, null].concat(kids));
  }

  // Adds the button to the toolbar's last group, just before the "..." menu.
  function addToToolbar(toolbar, button) {
    var kids = React.Children.toArray(toolbar.props.children);
    for (var i = kids.length - 1; i >= 0; i--) {
      if (hasClass(kids[i], 'scene-toolbar-group')) {
        var items = React.Children.toArray(kids[i].props.children);
        var at = Math.max(items.length - 1, 0);
        items.splice(at, 0, h('span', { key: 's2p-sync' }, button));
        kids[i] = withChildren(kids[i], items);
        return withChildren(toolbar, kids);
      }
    }
    kids.push(h('span', { key: 's2p-sync', className: 'scene-toolbar-group' }, button));
    return withChildren(toolbar, kids);
  }

  // Walks the rendered tree to the toolbar, copying only the elements on the
  // way, and returns the tree unchanged if there is no toolbar.
  function insertButton(node, button) {
    if (Array.isArray(node)) {
      var changed = false;
      var out = node.map(function (n) {
        var r = insertButton(n, button);
        if (r !== n) changed = true;
        return r;
      });
      return changed ? out : node;
    }
    if (!React.isValidElement(node)) return node;
    if (hasClass(node, 'scene-toolbar')) return addToToolbar(node, button);
    var kids = node.props && node.props.children;
    if (kids === undefined || kids === null) return node;
    var next = insertButton(kids, button);
    if (next === kids) return node;
    return Array.isArray(next) ? withChildren(node, next) : React.cloneElement(node, null, next);
  }

  var warned = false;

  api.patch.after('ScenePage', function () {
    var props = arguments[0] || {};
    var result = arguments[arguments.length - 1];
    var scene = props.scene;
    if (!scene || !scene.id) return result;
    var patched = insertButton(result, h(SceneSyncButton, { sceneId: scene.id }));
    if (patched === result && !warned) {
      warned = true;
      console.warn('Stash2Plex: scene toolbar not found; no Sync to Plex button on scene pages');
    }
    return patched;
  });

  api.patch.after('SceneList', function () {
    var props = arguments[0] || {};
    var result = arguments[arguments.length - 1];
    var selected = props.selectedIds;
    if (!result || !selected || !selected.size) return result;
    return h(React.Fragment, null, result,
      h(SelectionSyncBar, { ids: Array.from(selected.values()).map(String) }));
  });
})();
