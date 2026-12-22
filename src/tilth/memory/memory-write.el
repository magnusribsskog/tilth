;;; memory-write.el --- writes to the memory file -*- lexical-binding: t -*-

;; Codex asks a person before any command that loads this file runs. The rules that make
;; it ask are written by `tilth init` and match the command's first words, which is why
;; reading (memory-ops.el) and writing are separate files. Don't move a write function
;; into memory-ops.el: Codex would not ask about it.
;;
;; `tilth memory write …` runs this file. To run it by hand, use its absolute path, not ~/,
;; or the rule doesn't match:
;;   emacs --batch --load /path/to/tilth/memory/memory-write.el --eval "(memory-write-cli)" -- add "Title" category "kw1, kw2" --body 'TEXT'
;;   ... --eval "(memory-write-cli)" -- update <id> --category C --keywords "k1, k2" [--title "T"] [--body 'TEXT'] --review 'DIFF'
;;     (body optional on update: omit it to change only the heading/props)
;;   ... --eval "(memory-write-cli)" -- tag <id> "kw1, kw2" --review 'DIFF'
;;   update and tag need --review, the exact diff of the change. `tilth memory review …`
;;   prints it. Paste the diff itself, in single quotes, not "$(tilth memory review …)":
;;   the person who approves would see the substitution instead of the diff.
;;   ... --eval "(memory-write-cli)" -- relate <from> <to> <type> ["comment"]
;;
;; The text of an entry is given in the command, as --body 'TEXT', never on stdin: Codex
;; shows the person the command, so the text has to be in it.

(load (expand-file-name "memory-review.el" (file-name-directory (or load-file-name buffer-file-name))))   ; reads, and the review every update/tag must carry

;;; --- small helpers ---

(defun memory--today () (format-time-string "%Y-%m-%d"))

(defun memory--max-id ()
  "Highest entry id currently in memory.org (0 if empty)."
  (apply #'max 0 (delq nil (mapcar (lambda (e) (plist-get e :id)) (memory-list)))))

(defun memory--read-stdin ()
  "Return all of stdin as a UTF-8 string, right-trimmed. Empty string if none.
On native Windows there is no /dev/stdin: this returns empty, so the refusal of
a body on stdin does not fire there (unverified on Windows, 2026-10-29). What
the refusal protects still holds: no body is ever read FROM stdin, so a heredoc
there is ignored, and add without --body prints usage and writes nothing. What
is lost on Windows is the error that tells the writer why."
  (with-temp-buffer
    (let ((coding-system-for-read 'utf-8))
      (ignore-errors (insert-file-contents "/dev/stdin")))
    (string-trim-right (buffer-string))))

(defun memory--indent-body (content)
  "Indent each non-blank line of CONTENT by two spaces (matches export format;
also keeps any leading '*' off column 0 so it can't be read as a heading)."
  (mapconcat (lambda (line) (if (string-empty-p line) "" (concat "  " line)))
             (split-string (string-trim content) "\n")
             "\n"))

;;; --- buffer navigation (point assumed inside the memory.org buffer) ---

(defun memory--goto-entry (id)
  "Move point to the heading line of entry ID. Error if absent."
  (goto-char (point-min))
  (if (re-search-forward (format "^\\* \\[%d\\] " id) nil t)
      (beginning-of-line)
    (error "Entry [%d] not found" id)))

(defun memory--set-prop-line (key value)
  "Within the current entry's drawer, replace the value of :KEY:, preserving the
key text and its original spacing.  If :KEY: is absent, INSERT it immediately
before the drawer's :END: rather than erroring.

Older or imported entries may predate a property such as :KEYWORDS:. A setter
therefore creates a missing property inside an existing drawer. A missing
drawer is still an error, since that means the entry is malformed rather than
merely old.

Point must be on/after the heading."
  (save-excursion
    (org-back-to-heading t)
    ;; Only the drawer: a line of the text can look like a property too.
    (let ((end (save-excursion
                 (let ((next (save-excursion (outline-next-heading) (point))))
                   (unless (re-search-forward "^[ \t]*:END:[ \t]*$" next t)
                     (error "No :PROPERTIES: drawer in entry — cannot set :%s:" key))
                   (point)))))
      ;; [ \t], not [[:space:]]: in org-mode [[:space:]] matches newline, so a
      ;; bare ":KEYWORDS:" would let the match run on and overwrite the next line.
      (cond
       ((re-search-forward
         (format "^\\([ \t]*:%s:[ \t]*\\)\\(.*\\)$" key) end t)
        ;; A bare ":KEY:" has no space before the value; give it one.
        (replace-match (if (string-match-p "[ \t]\\'" (match-string 1)) value (concat " " value))
                       t t nil 2))
       (t
        (org-back-to-heading t)
        (if (re-search-forward "^\\([ \t]*\\):END:[ \t]*$" end t)
            (let ((indent (match-string 1)))
              (goto-char (match-beginning 0))
              (insert (format "%s:%s: %s\n" indent key value)))
          (error "No :PROPERTIES: drawer in entry — cannot set :%s:" key)))))))

;;; --- write with save ---

(defvar memory-history-dir (tilth-conf "memory_history")
  "Where earlier versions of memory.org are kept.  Asking makes the folder, and stops every
write if git could pick it up (tilth.config.memory_history).")

(defun memory--keep-previous ()
  "Keep memory.org as it is now, compressed, in memory-history-dir.  Return the copy's name."
  (let ((dir memory-history-dir))
    (let ((copy (expand-file-name (format-time-string "memory-%Y%m%d-%H%M%S-%6N.org.gz") dir))
          (coding-system-for-write 'no-conversion))
      (auto-compression-mode 1)                ; what makes a name ending in .gz compressed
      (with-temp-buffer
        (set-buffer-multibyte nil)
        (insert-file-contents-literally memory-org-file)
        (with-file-modes #o600 (write-region nil nil copy nil 'silent)))
      copy)))

(defun memory--commit (fn _what)
  "Open memory.org, run FN (which changes the buffer) and save.
The file as it was before is kept, compressed, if FN changed anything."
  (unless (file-exists-p memory-org-file)
    (error "memory.org not found at %s" memory-org-file))
  (let ((copy (memory--keep-previous))
        (buf (find-file-noselect memory-org-file)))
    (with-current-buffer buf
      (org-mode)
      (let ((before (buffer-string)))
        (condition-case problem (funcall fn)
          (error (delete-file copy)                    ; nothing was written, so there is nothing earlier to keep
                 (signal (car problem) (cdr problem))))
        (if (equal before (buffer-string))
            (delete-file copy)
          (let ((make-backup-files nil)) (save-buffer)))))))

;;; --- public write API ---

(defun memory--one-line (what s)
  "S, or an error if it has a line break: the rest would become lines, or an entry, of its own.
Refused and not mended, so that what is written is what the person approved."
  (when (and s (string-match-p "[\n\r]" s)) (error "The %s must be one line" what))
  s)

(defun memory-add (title category keywords-str content)
  "Append a new entry. Returns the new id."
  (memory--one-line "title" title) (memory--one-line "category" category) (memory--one-line "keywords" keywords-str)
  (let ((new-id (1+ (memory--max-id)))
        (today  (memory--today)))
    (memory--commit
     (lambda ()
       (goto-char (point-max))
       (skip-chars-backward "\n\t ")
       (delete-region (point) (point-max))
       (insert "\n\n"
               (format "* [%d] %s\n" new-id title)
               "  :PROPERTIES:\n"
               (format "  :CATEGORY: %s\n" category)
               (format "  :KEYWORDS: %s\n" (memory--normalize-keywords keywords-str))
               (format "  :CREATED:  %s\n" today)
               (format "  :UPDATED:  %s\n" today)
               "  :END:\n\n"
               (memory--indent-body content)
               "\n"))
     (format "memory: add [%d] %s" new-id title))
    new-id))

(defun memory-update (id content &optional category keywords-str title)
  "Replace prose body of entry ID with CONTENT (relations preserved), bump UPDATED.
CONTENT nil = leave body, only touch props. Optionally set CATEGORY / KEYWORDS-STR
/ TITLE.

TITLE is supported so a misleading or outdated heading can be corrected through
the same gate as its body rather than requiring a direct edit to memory.org."
  (memory--one-line "title" title) (memory--one-line "category" category) (memory--one-line "keywords" keywords-str)
  (memory--commit
   (lambda ()
     (memory--goto-entry id)
     (when title
       (org-back-to-heading t)
       (delete-region (point) (line-end-position))
       (insert (format "* [%d] %s" id title)))
     (when category    (memory--set-prop-line "CATEGORY" category))
     (when keywords-str (memory--set-prop-line "KEYWORDS" (memory--normalize-keywords keywords-str)))
     (memory--set-prop-line "UPDATED" (memory--today))
     (when (and content (not (string-empty-p content)))
       (org-back-to-heading t)
       (org-end-of-meta-data t)              ; point now at body start
       (let* ((body-start (point))
              (next (save-excursion (outline-next-heading) (point)))
              (rel-start (save-excursion
                           (save-restriction          ; as memory--split-relations shows it
                             (narrow-to-region body-start next)
                             (goto-char body-start)
                             (if (re-search-forward memory--relations-re nil t)
                                 (match-beginning 0)
                               next)))))
         (delete-region body-start rel-start)
         (goto-char body-start)
         (if (= rel-start next)
             (insert (memory--indent-body content) "\n")          ; no relations block
           (insert (memory--indent-body content) "\n\n")))))    ; keep blank line before Relations:
   (format "memory: update [%d]" id)))

(defun memory-tag (id new-kw-str)
  "Merge NEW-KW-STR into entry ID's keywords (de-duped, sorted), bump UPDATED."
  (memory--one-line "keywords" new-kw-str)
  (memory--commit
   (lambda ()
     (memory--goto-entry id)
     (let ((existing (org-entry-get nil "KEYWORDS")))
       (memory--set-prop-line
        "KEYWORDS" (memory--normalize-keywords (concat (or existing "") ", " new-kw-str))))
     (memory--set-prop-line "UPDATED" (memory--today)))
   (format "memory: tag [%d] %s" id new-kw-str)))

(defun memory-relate (from-id to-id type &optional comment)
  "Add relation FROM-ID -> TO-ID (TYPE, optional COMMENT) to FROM-ID's Relations block."
  (memory--one-line "type" type) (memory--one-line "comment" comment)
  (let ((to-title (plist-get (memory-get to-id) :title)))
    (unless to-title (error "Target entry [%d] not found" to-id))
    (memory--commit
     (lambda ()
       (memory--goto-entry from-id)
       (memory--set-prop-line "UPDATED" (memory--today))
       (org-back-to-heading t)
       (let* ((next (save-excursion (outline-next-heading) (point)))
              (rel-line (format "  - [%d] %s  (%s%s)" to-id to-title type
                                (if (and comment (not (string-empty-p comment)))
                                    (format " — %s" comment) ""))))
         (if (save-restriction
               (narrow-to-region (point) next)
               (and (re-search-forward memory--relations-re nil t) (goto-char (match-beginning 0))))
             (progn                                   ; append after existing relation lines
               (forward-line 1)
               (while (and (< (point) next)
                           (looking-at "^[[:space:]]*-[[:space:]]*\\["))
                 (forward-line 1))
               (insert rel-line "\n"))
           (progn                                     ; create the block at body end
             (goto-char next)
             (skip-chars-backward "\n")
             (insert "\n\n  Relations:\n" rel-line "\n")))))
     (format "memory: relate [%d] -> [%d] %s" from-id to-id type))))

;;; --- CLI dispatch ---

;; The text of an entry is in the command, as --body 'TEXT', because that is what Codex
;; shows the person who approves it. With a heredoc, Codex's rule may not match at all, and
;; with a file they would see only its name. Inside the single quotes, write an apostrophe
;; as ’, because a straight one ends the quote.
(defun memory--body (args)
  "Body text for add/update: the --body argument in ARGS, or nil."
  (when (memory--arg-val args "--body-file")
    (error "--body-file is retired: the gate would show the approver a path, not the text. Use --body 'TEXT'"))
  (unless (string-empty-p (memory--read-stdin))
    (error "Body on stdin refused: pass it as --body 'TEXT' (a heredoc bypasses the gate)"))
  (let ((body (memory--arg-val args "--body")))
    (and body (string-trim body))))

(defun memory-write-cli ()
  "Dispatch write commands from args after -- on the command line."
  (let ((args command-line-args-left))
    (setq command-line-args-left nil)
    (when (string= (car args) "--") (setq args (cdr args)))
    (pcase (car args)
      ("add"
       ;; Keywords are positional; a flag in their place means they were left
       ;; out, not that the keyword is "--body".
       (let* ((title (nth 1 args)) (category (nth 2 args))
              (kw (nth 3 args))
              (keywords (if (or (null kw) (string-prefix-p "--" kw)) "" kw))
              (content (or (memory--body args) "")))
         (if (or (null title) (null category) (string-empty-p content))
             (princ "usage: add \"Title\" category \"kw1, kw2\" --body 'TEXT'\n")
           (princ (format "Added [%d] %s\n" (memory-add title category keywords content) title)))))
      ("update"
       (let* ((id (string-to-number (nth 1 args))) (rest (cddr args))
              (category (memory--arg-val rest "--category"))
              (keywords (memory--arg-val rest "--keywords"))
              (title (memory--arg-val rest "--title"))
              (content (memory--body rest)))
         ;; Always given in full, so that the person who approves sees them.
         (unless (and category keywords)
           (error "update requires --category and --keywords, stated in full, and --review"))
         (memory-review-check (memory--arg-val rest "--review")
                              (memory-review-update id content category keywords title) "update")
         (memory-update id content category keywords title)
         (princ (format "Updated [%d]\n" id))))
      ("tag"
       (memory-review-check (memory--arg-val (cddr args) "--review")
                            (memory-review-tag (string-to-number (nth 1 args)) (nth 2 args)) "tag")
       (memory-tag (string-to-number (nth 1 args)) (nth 2 args))
       (princ (format "Tagged [%s]\n" (nth 1 args))))
      ("relate"
       ;; A relation needs a type.
       (if (or (null (nth 1 args)) (null (nth 2 args)) (null (nth 3 args)))
           (princ "usage: relate <from> <to> <type> [\"comment\"]\n")
         (memory-relate (string-to-number (nth 1 args)) (string-to-number (nth 2 args))
                        (nth 3 args) (nth 4 args))
         (princ (format "Related [%s] -> [%s] %s\n" (nth 1 args) (nth 2 args) (nth 3 args)))))
      (_ (princ "memory-write.el — add | update <id> | tag <id> | relate <from> <to> <type>\n")))))
