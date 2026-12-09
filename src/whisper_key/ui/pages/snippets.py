# ui/pages/snippets.py
# Spoken shortcuts, laid out like Wispr Flow's Snippets page: say a short
# phrase mid-dictation ("my email") and the full text is typed instead.
# ${date}, ${time} and ${clipboard} are filled in when a snippet is used.
# Snippets live in the user's own settings file (postprocess.snippets in
# user_settings.yaml), apply from the next dictation, and can be imported from
# a local CSV or text file. Nothing is sent anywhere.

import csv
import io
import tkinter as tk

from ..hub import BasePage
from ..kit import Button, Card, Field, new_window

EXAMPLES = (
    ('my email', 'alex@example.com'),
    ('my linkedin', 'https://www.linkedin.com/in/your-name/'),
    ('intro email', 'Hi! Great to meet you. Would love to find a time to chat this week.'),
)
PREVIEW_CHARS = 90


def normalize_trigger(trigger: str) -> str:
    return ' '.join((trigger or '').split()).lower()


# Returns the new snippet list with (trigger -> expansion) added, replacing an
# existing snippet with the same trigger. None when the input isn't usable.
def with_snippet(snippets, trigger: str, expansion: str):
    trigger = normalize_trigger(trigger)
    if not trigger or not (expansion or '').strip():
        return None
    kept = [dict(s) for s in (snippets or [])
            if isinstance(s, dict) and normalize_trigger(s.get('trigger', '')) != trigger]
    kept.append({'trigger': trigger, 'expansion': expansion.rstrip('\n')})
    return kept


def without_snippet(snippets, trigger: str):
    trigger = normalize_trigger(trigger)
    return [dict(s) for s in (snippets or [])
            if isinstance(s, dict) and normalize_trigger(s.get('trigger', '')) != trigger]


# Reads snippets from a local file the user picked: CSV with two columns
# (trigger, text; a header row is skipped), or plain text with one
# "trigger -> text" (or "trigger → text") per line. Returns [(trigger, text)].
def parse_import(text: str) -> list:
    pairs = []
    lines = [line for line in (text or '').splitlines() if line.strip()]
    if not lines:
        return pairs
    arrows = ('→', '->')
    if any(arrow in lines[0] for arrow in arrows):
        for line in lines:
            for arrow in arrows:
                if arrow in line:
                    trigger, expansion = line.split(arrow, 1)
                    pairs.append((trigger.strip(), expansion.strip()))
                    break
        return [(t, e) for t, e in pairs if t and e]
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 2:
            continue
        trigger, expansion = row[0].strip(), row[1].strip()
        if trigger.lower() in ('trigger', 'phrase', 'shortcut', 'snippet') and not pairs:
            continue   # a header row
        if trigger and expansion:
            pairs.append((trigger, expansion))
    return pairs


class Page(BasePage):
    title = 'Snippets'
    subtitle = 'The stuff you shouldn’t have to retype. Say a short phrase, get the full text.'

    def build(self, body):
        kit, p = self.kit, self.p
        self.action('Import', self._import, icon='upload')
        self.action('Add new', lambda: self._editor(), variant='primary', icon='plus')
        self._intro(body)
        self.query = tk.StringVar(master=self.hub.root)
        Field(body, kit, self.query, placeholder='Search snippets', icon='search').pack(fill='x', pady=(kit.px(18), 0))
        self.query.trace_add('write', lambda *_: self._refresh())
        self.list_area = tk.Frame(body, bg=p['bg'])
        self.list_area.pack(fill='x', pady=(kit.px(12), 0))
        self._refresh()

    def _snippets(self):
        self.hub.reload_config()
        return [s for s in ((self.hub.cm.config.get('postprocess') or {}).get('snippets') or [])
                if isinstance(s, dict)]

    # An explainer with examples, so the feature is obvious at a glance.
    def _intro(self, body):
        kit, p = self.kit, self.p
        bg = p['accent_soft']
        card = Card(body, kit, padding=22, fill=bg, outline=False)
        card.pack(fill='x')
        b = card.body
        kit.label(b, 'Save text you type often, then say a word to drop it in.', 'heading', bg=bg,
                  wrap=True).pack(fill='x')
        kit.label(b, 'An email address, a link, a sign-off, a prompt: say the phrase in any dictation '
                  'and the full text is typed in its place. ${date}, ${time} and ${clipboard} are '
                  'filled in for you.', 'small', 'text_muted', bg=bg, wrap=True).pack(fill='x', pady=(kit.px(4), kit.px(12)))
        for trigger, expansion in EXAMPLES:
            row = tk.Frame(b, bg=bg)
            row.pack(fill='x', pady=kit.px(3))
            # A chip sized to its text (a Card would take a fixed default width).
            label = f'“{trigger}”'
            chip_w, chip_h = kit.measure(label, 'small_strong') + kit.px(24), kit.px(30)
            chip = tk.Canvas(row, width=chip_w, height=chip_h, bg=bg, highlightthickness=0, bd=0)
            kit.round_rect(chip, 0, 0, chip_w, chip_h, kit.px(8), p['surface'])
            chip.create_text(chip_w // 2, chip_h // 2, text=label, fill=p['text'], font=kit.font('small_strong'))
            chip.pack(side='left')
            tk.Label(row, image=kit.icon('chevron_right', 14, p['text_faint']), bg=bg).pack(side='left', padx=kit.px(8))
            kit.label(row, expansion, 'small', 'text_muted', bg=bg).pack(side='left')

    def _refresh(self):
        kit, p = self.kit, self.p
        for child in self.list_area.winfo_children():
            child.destroy()
        snippets = self._snippets()
        q = self.query.get().strip().lower() if hasattr(self, 'query') else ''
        shown = [s for s in snippets if not q or q in str(s.get('trigger', '')).lower()
                 or q in str(s.get('expansion', '')).lower()]
        if not snippets:
            self.empty_state(self.list_area, 'snippets', 'No snippets yet',
                             'Use “Add new” to make your first one.')
            return
        if not shown:
            kit.label(self.list_area, 'No snippets match.', 'small', 'text_faint').pack(anchor='w')
            return
        card = Card(self.list_area, kit, padding=4)
        card.pack(fill='x')
        bg = p['surface']
        for i, item in enumerate(shown):
            if i:
                tk.Frame(card.body, bg=p['border'], height=max(1, kit.px(1))).pack(fill='x', padx=kit.px(12))
            trigger = str(item.get('trigger', ''))
            expansion = str(item.get('expansion', ''))
            row = tk.Frame(card.body, bg=bg)
            row.pack(fill='x', padx=kit.px(12), pady=kit.px(10))
            actions = tk.Frame(row, bg=bg)
            actions.pack(side='right')
            Button(actions, kit, '', lambda t=trigger, e=expansion: self._editor(t, e), variant='ghost',
                   icon='style', size='sm', bg=bg).pack(side='left')
            Button(actions, kit, '', lambda t=trigger: self._delete(t), variant='ghost', icon='trash',
                   size='sm', bg=bg).pack(side='left')
            preview = ' '.join(expansion.split())
            preview = preview[:PREVIEW_CHARS] + ('…' if len(preview) > PREVIEW_CHARS else '')
            line = tk.Frame(row, bg=bg)
            line.pack(side='left', fill='x', expand=True)
            kit.label(line, trigger, 'body_strong', bg=bg).pack(side='left')
            tk.Label(line, image=kit.icon('chevron_right', 14, p['text_faint']), bg=bg).pack(side='left', padx=kit.px(8))
            kit.label(line, preview, 'body', 'text_muted', bg=bg).pack(side='left')

    # Add or edit one snippet in a small dialog. Editing a trigger replaces
    # the old snippet, so renaming never leaves a duplicate behind.
    def _editor(self, trigger: str = '', expansion: str = ''):
        dialog, kit = new_window('Edit snippet' if trigger else 'New snippet', size=(480, 380),
                                 resizable=False, master=self.hub.root)
        dialog.transient(self.hub.root)
        p = kit.p
        body = kit.frame(dialog, bg=p['bg'])
        body.pack(fill='both', expand=True, padx=kit.px(24), pady=kit.px(20))
        kit.label(body, 'Edit snippet' if trigger else 'New snippet', 'title').pack(anchor='w')
        trigger_var = tk.StringVar(master=dialog, value=trigger)
        kit.label(body, 'When you say', 'small_strong').pack(anchor='w', pady=(kit.px(14), kit.px(4)))
        first = Field(body, kit, trigger_var, placeholder='e.g. my email')
        first.pack(fill='x')
        kit.label(body, 'Type this', 'small_strong').pack(anchor='w', pady=(kit.px(12), kit.px(4)))
        wrap = tk.Frame(body, bg=p['field'], highlightthickness=max(1, kit.px(1)),
                        highlightbackground=p['border'], highlightcolor=p['accent'])
        wrap.pack(fill='x')
        text = tk.Text(wrap, height=4, bd=0, highlightthickness=0, wrap='word', bg=p['field'], fg=p['text'],
                       insertbackground=p['text'], selectbackground=p['selection'], font=kit.font('body'),
                       padx=kit.px(10), pady=kit.px(8))
        text.pack(fill='x')
        text.insert('1.0', expansion)
        message = kit.label(body, '', 'small', 'danger')
        message.pack(anchor='w', pady=(kit.px(6), 0))

        def save():
            current = self._snippets()
            if trigger:
                current = without_snippet(current, trigger)
            updated = with_snippet(current, trigger_var.get(), text.get('1.0', 'end-1c'))
            if updated is None:
                message.configure(text='Enter a phrase and the text it should type.')
                return
            if self.hub.save('postprocess.snippets', updated):
                dialog.destroy()
                self.hub.toast('Snippet saved: works from your next dictation', 'success')
                self._refresh()
        row = kit.frame(body)
        row.pack(side='bottom', fill='x')
        Button(row, kit, 'Save', save, variant='primary', icon='check').pack(side='right')
        Button(row, kit, 'Cancel', dialog.destroy).pack(side='right', padx=(0, kit.px(8)))
        dialog.bind('<Escape>', lambda e: dialog.destroy())
        first.focus()

    def _delete(self, trigger):
        if self.hub.save('postprocess.snippets', without_snippet(self._snippets(), trigger)):
            self.hub.toast('Snippet deleted')
            self._refresh()

    # Imports snippets from a local file the user chooses; existing snippets
    # with the same trigger are replaced. The file is only read, never sent.
    def _import(self):
        from tkinter import filedialog
        path = filedialog.askopenfilename(parent=self.hub.root, title='Import snippets',
                                          filetypes=[('CSV or text', '*.csv *.txt'), ('All files', '*.*')])
        if not path:
            return
        try:
            with open(path, encoding='utf-8-sig') as f:
                pairs = parse_import(f.read())
        except (OSError, UnicodeDecodeError) as e:
            self.hub.toast(f"Couldn't read that file: {e}", 'danger')
            return
        if not pairs:
            self.hub.toast('No snippets found. Use two columns, or "phrase -> text" lines.', 'danger')
            return
        snippets = self._snippets()
        for trigger, expansion in pairs:
            snippets = with_snippet(snippets, trigger, expansion) or snippets
        if self.hub.save('postprocess.snippets', snippets):
            self.hub.toast(f"Imported {len(pairs)} snippet{'s' if len(pairs) != 1 else ''}", 'success')
            self._refresh()
