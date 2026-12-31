//! Dictation blacklist’s interface strings for the one-language tables.

#[rustfmt::skip]
pub(super) const FRENCH: &[(&str, &str)] = &[
    ("Dictation blacklist", "Blocage de la dictée"),
    ("Choose apps where the dictation shortcut does nothing, so the key stays theirs. Dictation works as usual everywhere else. On Wayland, the desktop consumes the shortcut instead of passing the key to the app", "Choisissez les apps où le raccourci de dictée ne fait rien, pour que la touche reste à l'app. La dictée fonctionne comme d'habitude partout ailleurs. Sous Wayland, le bureau intercepte le raccourci au lieu de transmettre la touche à l’application."),
    ("Except in", "Sauf dans"),
];

#[rustfmt::skip]
pub(super) const PORTUGUESE: &[(&str, &str)] = &[
    ("Dictation blacklist", "Lista de bloqueio do ditado"),
    ("Choose apps where the dictation shortcut does nothing, so the key stays theirs. Dictation works as usual everywhere else. On Wayland, the desktop consumes the shortcut instead of passing the key to the app", "Escolha os apps em que o atalho de ditado não faz nada, para que a tecla fique com eles. O ditado funciona como sempre em qualquer outro lugar. No Wayland, a área de trabalho consome o atalho em vez de passar a tecla para o aplicativo."),
    ("Except in", "Exceto em"),
];

#[rustfmt::skip]
pub(super) const RUSSIAN: &[(&str, &str)] = &[
    ("Dictation blacklist", "Чёрный список диктовки"),
    ("Choose apps where the dictation shortcut does nothing, so the key stays theirs. Dictation works as usual everywhere else. On Wayland, the desktop consumes the shortcut instead of passing the key to the app", "Выберите приложения, в которых сочетание для диктовки ничего не делает, чтобы клавиша оставалась у них. Везде в остальных местах диктовка работает как обычно. В Wayland рабочий стол перехватывает сочетание, вместо того чтобы передать клавишу приложению."),
    ("Except in", "Кроме"),
];

#[rustfmt::skip]
pub(super) const HUNGARIAN: &[(&str, &str)] = &[
    ("Dictation blacklist", "Diktálási blokkolólista"),
    ("Choose apps where the dictation shortcut does nothing, so the key stays theirs. Dictation works as usual everywhere else. On Wayland, the desktop consumes the shortcut instead of passing the key to the app", "Válassza ki azokat az alkalmazásokat, amelyekben a diktálási billentyűparancs nem csinál semmit, így a billentyű az övék marad. A diktálás mindenhol máshol a megszokott módon működik. Wayland esetében az asztali környezet veszi át a billentyűparancsot, ahelyett hogy továbbadná a billentyűt az alkalmazásnak."),
    ("Except in", "Kivéve:"),
];

#[rustfmt::skip]
pub(super) const ITALIAN: &[(&str, &str)] = &[
    ("Dictation blacklist", "Elenco di blocco della dettatura"),
    ("Choose apps where the dictation shortcut does nothing, so the key stays theirs. Dictation works as usual everywhere else. On Wayland, the desktop consumes the shortcut instead of passing the key to the app", "Scegli le app in cui la scorciatoia di dettatura non fa nulla, così il tasto resta a loro. La dettatura funziona come al solito ovunque altrove. Su Wayland, il desktop consuma la scorciatoia invece di passare il tasto all'app."),
    ("Except in", "Tranne in"),
];

#[rustfmt::skip]
pub(super) const DUTCH: &[(&str, &str)] = &[
    ("Dictation blacklist", "Blokkeerlijst voor dictatie"),
    ("Choose apps where the dictation shortcut does nothing, so the key stays theirs. Dictation works as usual everywhere else. On Wayland, the desktop consumes the shortcut instead of passing the key to the app", "Kies apps waarin de dictatiesneltoets niets doet, zodat de toets van die apps blijft. Dictatie werkt overal elders zoals gewoonlijk. Op Wayland verbruikt de desktop de sneltoets in plaats van de toets aan de app door te geven."),
    ("Except in", "Behalve in"),
];

#[rustfmt::skip]
pub(super) const TURKISH: &[(&str, &str)] = &[
    ("Dictation blacklist", "Dikte engelleme listesi"),
    ("Choose apps where the dictation shortcut does nothing, so the key stays theirs. Dictation works as usual everywhere else. On Wayland, the desktop consumes the shortcut instead of passing the key to the app", "Dikte kısayolunun hiçbir şey yapmadığı uygulamaları seçin; böylece tuş onlarda kalır. Dikte başka her yerde her zamanki gibi çalışır. Wayland'de masaüstü, tuşu uygulamaya geçirmek yerine kısayolu tüketir."),
    ("Except in", "Şunlar hariç"),
];
