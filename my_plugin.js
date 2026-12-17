(function () {
    'use strict';

    // Впишите сюда актуальный адрес туннеля (без слэша в конце)
    var BACKEND_URL = 'https://plugin-00ts.onrender.com';

    // Выбранный сервис хранится здесь, а не внутри компонента: иначе выбор
    // теряется при переходе с аниме на фильм или сериал
    var sharedService = 'collaps';

    try {
        var storedService = Lampa.Storage.get('collaps_service', 'collaps');
        if (storedService === 'kodik' || storedService === 'collaps') sharedService = storedService;
    } catch (e) {
        sharedService = 'collaps';
    }

    function MyCollapsComponent(object) {
        var self = this;
        var network = new Lampa.Reguest();
        var scroll = new Lampa.Scroll({ mask: true, over: true, step: 250 });
        var html = $('<div class="online-prestige" style="height: 100%; display: flex; flex-direction: column;"></div>');
        var filterBar = $('<div class="online-prestige__head my-collaps-head" style="display: flex; align-items: center; justify-content: flex-start; gap: 0.7em; padding: 0.8em 1.2em; flex-wrap: nowrap; overflow-x: auto; overflow-y: hidden; -webkit-overflow-scrolling: touch; flex-shrink: 0;"></div>');
        var last_focus;

        var selectedSeasonIdx = 0;
        var selectedVoiceIdx = 0;
        var selectedFormat = '1080p';
        var currentData = null;
        var customSearchTitle = '';

        // Текущий сервис: collaps | kodik
        var selectedService = sharedService;
        var selectedSeasonNum = 0;
        var selectedVoiceId = '';
        var headerOptions = null;

        function setService(name) {
            if (name !== 'kodik' && name !== 'collaps') return;
            if (name === selectedService) return;

            selectedService = name;
            sharedService = name;

            // Озвучка и сезон у Collaps и Kodik разные, поэтому сбрасываем
            selectedSeasonNum = 0;
            selectedVoiceId = '';

            try { Lampa.Storage.set('collaps_service', name); } catch (e) {}
        }

        function getMovieTitle() {
            if (customSearchTitle) return customSearchTitle;
            var m = object.movie || {};
            if (currentData && currentData.title && currentData.title !== 'Видео') return currentData.title;
            return m.title || m.name || m.original_title || m.original_name || 'Видео';
        }

        // Адрес запроса к бэкенду для текущего сервиса
        function buildUrl() {
            var movie = object.movie || {};
            var kp_id = movie.kinopoisk_id || '';
            var imdb_id = movie.imdb_id || '';
            var url;

            if (selectedService === 'kodik') {
                url = BACKEND_URL + '/api/kodik?kp=' + encodeURIComponent(kp_id) + '&imdb=' + encodeURIComponent(imdb_id);
                if (customSearchTitle) url += '&title=' + encodeURIComponent(customSearchTitle);
                if (selectedVoiceId) url += '&voice=' + encodeURIComponent(selectedVoiceId);
                if (selectedSeasonNum) url += '&season=' + encodeURIComponent(selectedSeasonNum);
            } else {
                url = BACKEND_URL + '/api/collaps?kp=' + encodeURIComponent(kp_id) + '&imdb=' + encodeURIComponent(imdb_id);
                if (customSearchTitle) url += '&title=' + encodeURIComponent(customSearchTitle);
            }

            return url;
        }

        function makeHeadChip(iconHtml, label, badgeText, maxBadgeWidth) {
            var inner = '';
            if (iconHtml) inner += '<span style="display:flex;align-items:center;">' + iconHtml + '</span>';
            if (label) inner += '<span style="font-size: 1em; white-space: nowrap;">' + label + '</span>';
            if (badgeText) {
                var styleMax = maxBadgeWidth ? 'max-width: ' + maxBadgeWidth + ';' : '';
                inner += '<span class="my-collaps-chip__badge" style="' + styleMax + '">' + badgeText + '</span>';
            }
            return $('<div class="selector my-collaps-chip">' + inner + '</div>');
        }

        this.renderHeader = function (options) {
            headerOptions = options;
            filterBar.empty();

            // 1. Кнопка перехода на карточку фильма
            var infoSvg = '<svg width="1.2em" height="1.2em" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="3"></rect><line x1="8" y1="8" x2="16" y2="8"></line><line x1="8" y1="12" x2="16" y2="12"></line><line x1="8" y1="16" x2="12" y2="16"></line></svg>';
            var btnCard = makeHeadChip(infoSvg, '', '');
            btnCard.on('hover:enter', function () {
                Lampa.Activity.backward();
            });
            filterBar.append(btnCard);

            // 2. Поиск / Уточнить название
            var searchSvg = '<svg width="1.15em" height="1.15em" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><circle cx="11" cy="11" r="8"></circle><line x1="21" y1="21" x2="16.65" y2="16.65"></line></svg>';
            var btnSearch = makeHeadChip(searchSvg, '', getMovieTitle(), '16em');
            btnSearch.on('hover:enter', function () {
                openRefineMenu();
            });
            filterBar.append(btnSearch);

            // 3. Источник: Collaps DASH / Collaps HLS / Kodik
            var sourceBadge = (selectedService === 'kodik')
                ? 'Kodik'
                : ((selectedFormat === '1080p') ? 'Collaps DASH' : 'Collaps HLS');
            var btnSource = makeHeadChip('', 'Источник', sourceBadge, '');
            btnSource.on('hover:enter', function () {
                Lampa.Select.show({
                    title: 'Источник',
                    items: [
                        { title: 'Collaps DASH (1080p)', action: 'dash', selected: selectedService === 'collaps' && selectedFormat === '1080p' },
                        { title: 'Collaps HLS (720p)', action: 'hls', selected: selectedService === 'collaps' && selectedFormat === '720p' },
                        { title: 'Kodik', action: 'kodik', selected: selectedService === 'kodik' }
                    ],
                        onSelect: function (item) {
                        if (item.action === 'kodik') {
                            setService('kodik');
                        } else {
                            setService('collaps');
                            selectedFormat = item.action === 'dash' ? '1080p' : '720p';
                        }
                        options.onRefresh();
                    },
                    onBack: function () { Lampa.Controller.toggle('content'); }
                });
            });
            filterBar.append(btnSource);

            // 4. Фильтр (для сериалов)
            if (options.filterBadge) {
                var btnFilter = makeHeadChip('', 'Фильтр', options.filterBadge, '16em');
                btnFilter.on('hover:enter', options.onOpenFilter);
                filterBar.append(btnFilter);
            }
        };

        this.create = function () {
            var movie = object.movie || {};
            var kp_id = movie.kinopoisk_id || '';
            var imdb_id = movie.imdb_id || '';

            scroll.render().css({ 'overflow-y': 'auto', '-webkit-overflow-scrolling': 'touch', 'touch-action': 'pan-y' });
            html.append(filterBar).append(scroll.render());

            // Шапка рисуется сразу: чип «Источник» должен быть доступен
            // даже если запрос упал и данные ещё не пришли
            this.renderHeader({
                onRefresh: function () { self.load(buildUrl(), false); }
            });

            if (!kp_id && !imdb_id && !customSearchTitle) {
                this.empty('У фильма нет Kinopoisk или IMDb ID');
                return this.render();
            }

            this.load(buildUrl());
            return this.render();
        };

        this.load = function (url, allowFallback) {
            if (typeof allowFallback !== 'boolean') allowFallback = true;

            var component = this;
            this.activity.loader(true);
            scroll.clear();
            filterBar.empty();

            // Если выбранный сервис не ответил - один раз пробуем другой,
            // чтобы не застрять на одном источнике
            function fail(message) {
                if (allowFallback) {
                    var other = selectedService === 'kodik' ? 'collaps' : 'kodik';
                    setService(other);
                    Lampa.Noty.show('Источник недоступен, пробуем ' + (other === 'kodik' ? 'Kodik' : 'Collaps'));
                    return component.load(buildUrl(), false);
                }

                component.empty(message);
            }

            network.native(url, function (data) {
                this.activity.loader(false);
                if (!data || data.error) {
                    return fail('Ошибка: ' + (data ? data.error : 'пустой ответ'));
                }

                currentData = data;

                if (data.service) setService(data.service);
                if (typeof data.voice_index === 'number') selectedVoiceIdx = data.voice_index;
                if (data.season) selectedSeasonNum = data.season;
                if (data.service === 'kodik') selectedSeasonIdx = 0;

                if (data.type === 'serial' && data.seasons && data.seasons.length) {
                    this.renderSerial();
                } else if (data.variants) {
                    this.buildMovie(data);
                } else {
                    this.empty('Поток не найден');
                }
            }.bind(this), function () {
                this.activity.loader(false);
                fail('Нет связи с сервером парсера');
            }.bind(this));
        };

        function clearAllTimelines(onlyWatched) {
            if (!currentData) return;

            function processHash(h) {
                var tl = Lampa.Timeline.view(h);
                if (!onlyWatched || (tl.percent || 0) >= 90) {
                    Lampa.Timeline.update({ hash: h, percent: 0, time: 0, duration: tl.duration || 0 });
                }
            }

            if (currentData.type === 'serial' && currentData.seasons) {
                currentData.seasons.forEach(function (s) {
                    var sNum = s.season || 1;
                    (s.episodes || []).forEach(function (ep) {
                        var eNum = ep.episode || 1;
                        processHash(Lampa.Utils.hash(object.movie.id + '_collaps_s' + sNum + '_e' + eNum));
                    });
                });
                self.renderSerial();
            } else {
                processHash(Lampa.Utils.hash(object.movie.id + '_collaps_movie'));
                if (currentData.variants) self.buildMovie(currentData);
            }

            Lampa.Noty.show(onlyWatched ? 'Все метки просмотра очищены' : 'Все тайм-коды очищены');
        }

        this.createCard = function (title, badge, hash, playUrl, onPlay) {
            var card = $('<div class="selector my-collaps-card">' +
                '<div style="display: flex; justify-content: space-between; align-items: center; gap: 1em; width: 100%;">' +
                    '<div style="font-size: 1.15em; font-weight: 500; display: flex; align-items: center; gap: 0.5em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">' +
                        '<span class="watched-mark" style="display: none; color: #4caf50; font-weight: bold;">✓</span>' +
                        '<span>' + title + '</span>' +
                    '</div>' +
                    '<div style="opacity: 0.7; font-size: 0.95em; white-space: nowrap; flex-shrink: 0;">' + badge + '</div>' +
                '</div>' +
                '<div class="timeline-bar" style="position: absolute; bottom: 0; left: 0; height: 3px; width: 0%; background: #fff;"></div>' +
            '</div>');

            function updateVisualProgress() {
                var tl = Lampa.Timeline.view(hash);
                var percent = tl.percent || 0;
                card.find('.timeline-bar').css('width', percent + '%');
                if (percent >= 90) {
                    card.find('.watched-mark').show();
                    card.addClass('is-watched');
                } else {
                    card.find('.watched-mark').hide();
                    card.removeClass('is-watched');
                }
            }

            updateVisualProgress();

            card.on('hover:focus', function (e) {
                last_focus = e.target;
                scroll.update($(e.target), true);
            });

            card.on('hover:enter', function () {
                onPlay(Lampa.Timeline.view(hash));
            });

            card.on('hover:long', function () {
                var tl = Lampa.Timeline.view(hash);

                Lampa.Select.show({
                    title: 'Действие',
                    items: [
                        { title: 'Запустить плеер - Lampa', action: 'play' },
                        { title: 'Видео', separator: true },
                        { title: 'Пометить', action: 'mark' },
                        { title: 'Снять отметку', action: 'unmark' },
                        { title: 'Сбросить тайм-код', action: 'reset' },
                        { title: 'Копировать ссылку на видео', action: 'copy' },
                        { title: 'Еще', separator: true },
                        { title: 'Очистить все метки', action: 'clear_marks' },
                        { title: 'Очистить все тайм-коды', action: 'clear_timelines' },
                        { title: 'Уточнить название', action: 'refine_title' }
                    ],
                    onSelect: function (item) {
                        if (item.action === 'play') {
                            onPlay(Lampa.Timeline.view(hash));
                        } else if (item.action === 'mark') {
                            Lampa.Timeline.update({ hash: hash, percent: 100, time: tl.duration || 100, duration: tl.duration || 100 });
                            updateVisualProgress();
                            Lampa.Noty.show('Отмечено как просмотренное');
                        } else if (item.action === 'unmark') {
                            Lampa.Timeline.update({ hash: hash, percent: 0, time: 0, duration: tl.duration || 0 });
                            updateVisualProgress();
                            Lampa.Noty.show('Отметка снята');
                        } else if (item.action === 'reset') {
                            Lampa.Timeline.update({ hash: hash, percent: 0, time: 0, duration: tl.duration || 0 });
                            updateVisualProgress();
                            Lampa.Noty.show('Тайм-код сброшен');
                        } else if (item.action === 'copy') {
                            if (Lampa.Utils && Lampa.Utils.copyTextToClipboard) {
                                Lampa.Utils.copyTextToClipboard(playUrl, function () {
                                    Lampa.Noty.show('Ссылка скопирована');
                                }, function () {
                                    Lampa.Noty.show('Не удалось скопировать ссылку');
                                });
                            }
                        } else if (item.action === 'clear_marks') {
                            clearAllTimelines(true);
                        } else if (item.action === 'clear_timelines') {
                            clearAllTimelines(false);
                        } else if (item.action === 'refine_title') {
                            openRefineMenu();
                            return;
                        }

                        Lampa.Controller.toggle('content');
                    },
                    onBack: function () { Lampa.Controller.toggle('content'); }
                });
            });

            return card;
        };

        function applySearchTitle(newTitle) {
            if (!newTitle) return;
            if (!currentData) currentData = {};
            customSearchTitle = newTitle;

            self.load(buildUrl());
        }

        function openRefineMenu() {
            var m = object.movie || {};
            var ruTitle = m.title || m.name || '';
            var origTitle = m.original_title || m.original_name || '';
            var relDate = m.release_date || m.first_air_date || '';
            var year = relDate ? String(relDate).slice(0, 4) : '';
            var activeTitle = getMovieTitle();

            var items = [
                { title: 'Указать название', action: 'custom' },
                { title: 'Глобальный поиск', action: 'global' }
            ];

            var altNames = [];
            if (ruTitle) altNames.push(ruTitle);
            if (origTitle && origTitle !== ruTitle) altNames.push(origTitle);

            if (altNames.length) {
                items.push({ title: 'Другие названия', separator: true });
                altNames.forEach(function (name) {
                    items.push({ title: name, val: name, selected: name === activeTitle });
                });
            }

            var combos = [];
            if (ruTitle) {
                combos.push(ruTitle);
                if (year) combos.push(ruTitle + ' ' + year);
            }
            if (ruTitle && origTitle && origTitle !== ruTitle) {
                combos.push(ruTitle + ' ' + origTitle);
                if (year) combos.push(ruTitle + ' ' + origTitle + ' ' + year);
            }
            if (origTitle && origTitle !== ruTitle) {
                combos.push(origTitle);
                if (year) combos.push(origTitle + ' ' + year);
            }

            if (combos.length) {
                items.push({ title: 'Комбинации', separator: true });
                combos.forEach(function (c) {
                    items.push({ title: c, val: c });
                });
            }

            Lampa.Select.show({
                title: 'Уточнить',
                items: items,
                onSelect: function (item) {
                    if (item.action === 'custom') {
                        Lampa.Input.edit({
                            title: 'Указать название',
                            value: activeTitle,
                            free: true,
                            nosave: true
                        }, function (newVal) {
                            if (newVal) applySearchTitle(newVal);
                            Lampa.Controller.toggle('content');
                        });
                        return;
                    } else if (item.action === 'global') {
                        Lampa.Search.open({ input: activeTitle });
                        return;
                    } else if (item.val) {
                        applySearchTitle(item.val);
                    }
                    Lampa.Controller.toggle('content');
                },
                onBack: function () { Lampa.Controller.toggle('content'); }
            });
        }

        this.buildMovie = function (data) {
            scroll.clear();
            last_focus = null;

            var hasDash = data.variants.some(function (v) { return Boolean(v.dash); });
            if (!hasDash && selectedService === 'collaps') selectedFormat = '720p';

            this.renderHeader({
                onRefresh: function () { self.load(buildUrl(), false); }
            });

            var hash = Lampa.Utils.hash(object.movie.id + '_collaps_movie');
            var movieTitle = getMovieTitle();

            // --- ВСТАВЛЯЕМ СЮДА (вместо старого data.variants.forEach) ---
            var voiceNames = data.variants.map(function (item) { return item.voice; });

            data.variants.forEach(function (v, idx) {
                var useDash = (selectedService === 'collaps' && selectedFormat === '1080p' && v.dash);
                var playUrl = useDash ? v.dash : (v.url || v.hls || '');
                var qLabel = useDash ? '1080p DASH' : (selectedService === 'kodik' ? 'Kodik • Смотреть' : (selectedService === 'turbo' ? 'Turbo • Смотреть' : '720p HLS • Смотреть'));

                var card = this.createCard((idx + 1) + '. ' + v.voice, qLabel, hash, playUrl, function (timeline) {
                    Lampa.Player.play({
                        title: movieTitle + ' (' + v.voice + ')',
                        url: playUrl,
                        voices: selectedService === 'collaps' ? voiceNames : [],
                        subtitles: data.subtitles || [],
                        timeline: timeline
                    });
                });
                scroll.append(card);
            }.bind(this));
            // --- КОНЕЦ ВСТАВКИ ---

            scroll.append($('<div style="height: 5.5em; flex-shrink: 0;"></div>'));
            this.start();
        };


        this.renderSerial = function () {
            scroll.clear();
            filterBar.empty();
            last_focus = null;

            var seasons = currentData.seasons;
            var curSeason = seasons[selectedSeasonIdx] || seasons[0];
            var episodes = curSeason.episodes || [];
            var voices = (episodes[0] && episodes[0].voices && episodes[0].voices.length)
                ? episodes[0].voices
                : [{ name: 'По умолчанию', stream_idx: 0 }];

            if (!voices[selectedVoiceIdx]) selectedVoiceIdx = 0;
            var curVoice = voices[selectedVoiceIdx];

            var hasDash = Boolean(episodes[0] && episodes[0].dash);
            if (!hasDash && selectedService !== 'kodik') selectedFormat = '720p';

            var seasonNum = curSeason.season || 1;
            var filterBadge = 'Сезон ' + seasonNum + ', ' + curVoice.name;
            var sourceName = (selectedService === 'kodik')
                ? 'Kodik'
                : ((selectedFormat === '1080p' && hasDash) ? 'Collaps DASH' : 'Collaps HLS');

            var openFilterMenu = function () {
                Lampa.Select.show({
                    title: 'Фильтр',
                    items: [
                        { title: 'Источник', subtitle: sourceName, action: 'source' },
                        { title: 'Сезон', subtitle: 'Сезон ' + seasonNum, selected: true, action: 'season' },
                        { title: 'Озвучка', subtitle: curVoice.name, action: 'voice' }
                    ],
                    onSelect: function (item) {
                        if (item.action === 'source') {
                            var sItems = [
                                { title: 'Collaps DASH (1080p Full HD)', action: 'dash', selected: selectedService === 'collaps' && selectedFormat === '1080p' },
                                { title: 'Collaps HLS (720p)', action: 'hls', selected: selectedService === 'collaps' && selectedFormat === '720p' },
                                { title: 'Kodik', action: 'kodik', selected: selectedService === 'kodik' }
                            ];
                            Lampa.Select.show({
                                title: 'Источник',
                                items: sItems,
                                onSelect: function (s) {
                                    if (s.action === 'kodik') {
                                        setService('kodik');
                                    } else {
                                        setService('collaps');
                                        selectedFormat = s.action === 'dash' ? '1080p' : '720p';
                                    }
                                    self.load(buildUrl(), false);
                                },
                                onBack: openFilterMenu
                            });
                        } else if (item.action === 'season') {
                            if (selectedService === 'kodik') {
                                // Kodik отдаёт один сезон за раз, поэтому меняем сезон запросом
                                var seasonList = currentData.season_list || [seasonNum];
                                Lampa.Select.show({
                                    title: 'Сезон',
                                    items: seasonList.map(function (s) {
                                        return { title: 'Сезон ' + s, val: s, selected: s === seasonNum };
                                    }),
                                    onSelect: function (s) {
                                        selectedSeasonNum = s.val;
                                        self.load(buildUrl(), false);
                                    },
                                    onBack: openFilterMenu
                                });
                            } else {
                                Lampa.Select.show({
                                    title: 'Сезон',
                                    items: seasons.map(function (s, i) {
                                        return { title: 'Сезон ' + (s.season || 1), index: i, selected: i === selectedSeasonIdx };
                                    }),
                                    onSelect: function (s) { selectedSeasonIdx = s.index; this.renderSerial(); }.bind(this),
                                    onBack: openFilterMenu
                                });
                            }
                        } else if (item.action === 'voice') {
                            Lampa.Select.show({
                                title: 'Озвучка',
                                items: voices.map(function (v, i) {
                                    return { title: v.name, index: i, selected: i === selectedVoiceIdx };
                                }),
                                onSelect: function (v) {
                                    selectedVoiceIdx = v.index;
                                    if (selectedService === 'kodik') {
                                        selectedVoiceId = String(voices[v.index].stream_idx);
                                        self.load(buildUrl(), false);
                                    } else {
                                        this.renderSerial();
                                    }
                                }.bind(this),
                                onBack: openFilterMenu
                            });
                        }
                    }.bind(this),
                    onBack: function () { Lampa.Controller.toggle('content'); }
                });
            }.bind(this);

        this.renderHeader({
                filterBadge: filterBadge,
                onOpenFilter: openFilterMenu,
                onRefresh: function () { self.load(buildUrl(), false); }
            });

            // --- ВСТАВЛЯЕМ СРАЗУ ПОСЛЕ this.renderHeader ---
            var movieTitle = getMovieTitle();
            var playlist = [];
            var voiceNames = voices.map(function (v) { return v.name; });

            episodes.forEach(function (ep) {
                var eNum = ep.episode || 1;
                var epTitle = ep.title || ('Серия ' + eNum);
                var hash = Lampa.Utils.hash(object.movie.id + '_collaps_s' + seasonNum + '_e' + eNum);
                var timeline = Lampa.Timeline.view(hash);

                var useDash = (selectedService === 'collaps' && selectedFormat === '1080p' && ep.dash);
                var playUrl;

                if (selectedService === 'kodik') {
                    // У Kodik ссылка уже привязана к выбранной озвучке
                    playUrl = ep.hls || '';
                } else if (selectedService === 'turbo') {
                    playUrl = (ep.voice_urls && ep.voice_urls[String(curVoice.stream_idx)]) || ep.hls || '';
                } else {
                    var sep = (ep.hls && ep.hls.indexOf('?') !== -1) ? '&' : '?';
                    var hlsWithAudio = ep.hls ? (ep.hls + sep + 'audio=' + curVoice.stream_idx) : '';
                    playUrl = (useDash ? ep.dash : hlsWithAudio) || ep.hls || '';
                }

                var qLabel = useDash ? '1080p DASH' : (selectedService === 'kodik' ? 'Kodik' : (selectedService === 'turbo' ? 'Turbo' : '720p HLS'));

                var videoObj = {
                    title: movieTitle + ' — С' + seasonNum + 'Э' + eNum + ' (' + curVoice.name + ')',
                    url: playUrl,
                    voices: selectedService === 'collaps' ? voiceNames : [],
                    subtitles: ep.subtitles || [],
                    timeline: timeline,
                    season: seasonNum,
                    episode: eNum
                };
                playlist.push(videoObj);

                var card = this.createCard(epTitle, curVoice.name + ' • ' + qLabel, hash, playUrl, function () {
                    Lampa.Player.play(videoObj);
                    Lampa.Player.playlist(playlist);
                });
                scroll.append(card);
            }.bind(this));
            // --- КОНЕЦ ВСТАВКИ ---

            scroll.append($('<div style="height: 5.5em; flex-shrink: 0;"></div>'));
            this.start();
        };


        this.empty = function (text) {
            // Шапку возвращаем, иначе на экране ошибки нечем переключать источник
            if (headerOptions) this.renderHeader(headerOptions);

            scroll.clear();
            scroll.append($('<div class="selector" style="padding: 30px 1.25em; opacity: 0.75;">' + text + '</div>'));
            scroll.append($('<div class="selector" style="padding: 0 1.25em 30px; opacity: 0.5; font-size: 0.95em;">Сменить сервис можно в чипе «Источник» сверху.</div>'));
            this.start();
        };


        this.start = function () {
            Lampa.Controller.add('content', {
                toggle: function () {
                    Lampa.Controller.collectionSet(html);
                    Lampa.Controller.collectionFocus(last_focus || false, html);
                },
                up: function () { if (Navigator.canmove('up')) Navigator.move('up'); },
                down: function () { if (Navigator.canmove('down')) Navigator.move('down'); },
                left: function () { if (Navigator.canmove('left')) Navigator.move('left'); },
                right: function () { if (Navigator.canmove('right')) Navigator.move('right'); },
                back: function () { Lampa.Activity.backward(); }
            });
            Lampa.Controller.toggle('content');
        };

        this.pause = function () {};
        this.stop = function () {};
        this.render = function () { return html; };
        this.destroy = function () { network.clear(); scroll.destroy(); html.remove(); };
    }

    function startPlugin() {
        if (!$('#my-collaps-styles').length) {
            $('head').append(
                '<style id="my-collaps-styles">' +
                    '.my-collaps-head::-webkit-scrollbar { display: none; }' +
                    '.my-collaps-head { scrollbar-width: none; -ms-overflow-style: none; }' +
                    '.my-collaps-chip { display: inline-flex; align-items: center; gap: 0.5em; padding: 0.6em 0.9em; background: rgba(255,255,255,0.1); color: #fff; border-radius: 0.6em; cursor: pointer; flex-shrink: 0; transition: transform 0.15s, background 0.15s; }' +
                    '.my-collaps-chip.focus { background: #fff !important; color: #000 !important; transform: scale(1.03); }' +
                    '.my-collaps-chip__badge { background: rgba(255,255,255,0.2); padding: 0.15em 0.5em; border-radius: 0.35em; font-size: 0.9em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; display: inline-block; }' +
                    '.my-collaps-chip.focus .my-collaps-chip__badge { background: rgba(0,0,0,0.15); color: #000; }' +
                    '.my-collaps-card { display: block; width: 100%; box-sizing: border-box; padding: 1em 1.25em; margin-bottom: 0.65em; background: rgba(255,255,255,0.08); color: #fff; border-radius: 0.65em; cursor: pointer; position: relative; overflow: hidden; transition: transform 0.15s, background 0.15s; }' +
                    '.my-collaps-card.is-watched { opacity: 0.65; }' +
                    '.my-collaps-card.focus, .my-collaps-card.hover { background: #fff !important; color: #000 !important; opacity: 1 !important; transform: scale(1.01); }' +
                    '.my-collaps-card.focus .timeline-bar, .my-collaps-card.hover .timeline-bar { background: #000 !important; }' +
                    '</style>'
            );
        }

        Lampa.Component.add('my_collaps', MyCollapsComponent);

        var currentPlayingVoices = [];

        Lampa.Player.listener.follow('start', function (data) {
            currentPlayingVoices = (data && Array.isArray(data.voices)) ? data.voices : [];
        });

        Lampa.Player.listener.follow('destroy', function () {
            currentPlayingVoices = [];
        });

        var origSelectShow = Lampa.Select.show;
        Lampa.Select.show = function (params) {
            if (currentPlayingVoices.length && params && params.items && params.items.length) {
                var menuTitle = String(params.title || '').toLowerCase();
                var isAudioTitle = /(аудио|звук|озвуч|дорожк|audio|sound|track)/i.test(menuTitle);
                var isAudioPattern = params.items.some(function (it) {
                    return it && typeof it.title === 'string' && /^\d+\s*\/\s*[a-z0-9_-]+/i.test(it.title.trim());
                });

                if (isAudioTitle || isAudioPattern) {
                    params.items.forEach(function (it, idx) {
                        if (currentPlayingVoices[idx]) {
                            it.title = currentPlayingVoices[idx];
                        }
                    });
                }
            }
            return origSelectShow.apply(this, arguments);
        };




        Lampa.Listener.follow('full', function (e) {
            if (e.type !== 'complite') return;

            var render = e.object.activity.render();
            if (render.find('.my-collaps-btn').length) return;

            var btn = $(
                '<div class="full-start__button selector view--online-collaps my-collaps-btn">' +
                    '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' +
                        '<rect x="2" y="3" width="20" height="14" rx="2" ry="2"></rect>' +
                        '<polygon points="10 8 15 10.5 10 13 10 8" fill="currentColor" stroke="none"></polygon>' +
                        '<line x1="8" y1="21" x2="16" y2="21"></line>' +
                        '<line x1="12" y1="17" x2="12" y2="21"></line>' +
                    '</svg>' +
                    '<span>Онлайн</span>' +
                '</div>'
            );

            btn.on('hover:enter', function () {
                Lampa.Activity.push({
                    url: '',
                    title: 'Онлайн',
                    component: 'my_collaps',
                    movie: e.data.movie,
                    page: 1
                });
            });

            // Вставляем строго после кнопки торрентов (.view--torrent),
            // чтобы Lampa сама прятала кнопку в "Смотреть" и разрешала выносить её зажатием
            var torrentBtn = render.find('.view--torrent');
            if (torrentBtn.length) {
                torrentBtn.after(btn);
            } else {
                render.find('.full-start__button').first().after(btn);
            }
        });
    }

    if (window.appready) startPlugin();
    else Lampa.Listener.follow('app', function (e) { if (e.type == 'ready') startPlugin(); });
})();
