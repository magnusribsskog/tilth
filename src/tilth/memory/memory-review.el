;;; memory-review.el --- shows what a write to the memory file would change -*- lexical-binding: t -*-
;; `update` and `tag` carry --review: a unified diff of the entry as
;; it is against the entry as it would be (title, category, every keyword, body,
;; and the Relations block, which the writer keeps). The writer recomputes that
;; diff and refuses a missing, altered or outdated one. So the person who approves
;; the command sees exactly what will change.
;;
;; This file writes nothing, so Codex doesn't ask before it runs. It prints the review
;; a write must carry:
;;   emacs --batch --load /ABS/tilth/src/tilth/memory/memory-review.el \
;;     --eval "(memory-review-cli)" -- update <id> --category C --keywords "k1, k2" [--title "T"] [--body 'TEXT']
;;   ... -- tag <id> "kw1, kw2"
;; (or: tilth memory review update|tag …). Paste the output, single-quoted, as
;; --review in the write command.
;;
;; The review is canonical: straight apostrophes print as ’ (a straight one would
;; end the single quote around it in the command), and trailing newlines are not
;; significant (shell command substitution drops them). Nothing else is
;; normalised: every other character of the diff must match.

(load (expand-file-name "memory-ops.el" (file-name-directory (or load-file-name buffer-file-name))))

(defun memory--normalize-keywords (s)
  "Comma-split S, trim, drop blanks, de-dupe, sort, rejoin with ', '."
  (mapconcat #'identity
             (sort (delete-dups (mapcar #'string-trim (split-string (or s "") "," t " *")))
                   #'string<)
             ", "))

(defun memory--arg-val (args flag)
  "Value following FLAG in ARGS list, or nil."
  (let ((m (member flag args))) (and m (cadr m))))

(defun memory--dedent (s)
  "Drop the two-space export indent from each line of S."
  (mapconcat (lambda (l) (string-remove-prefix "  " l)) (split-string s "\n") "\n"))

(defconst memory--relations-re
  "^[ \t]*Relations:[ \t]*\\(?:\n[ \t]*\\)*\\(?:\n[ \t]*-[ \t]*\\[[0-9]+\\]\\|\\'\\)"
  "Where an entry's Relations block starts: a line that is only `Relations:', with a relation
(or nothing more) after it. A sentence that ends in `Relations:' on a line of its own is text.")

(defun memory--split-relations (content)
  "(BODY . RELATIONS) of an entry's CONTENT; RELATIONS is nil when there are none.
The Relations block is the one memory-update preserves: from where
`memory--relations-re' matches to the end of the entry."
  (let ((c (memory--dedent (string-trim content))))
    (if (string-match memory--relations-re c)
        (cons (string-trim (substring c 0 (match-beginning 0)))
              (string-trim (substring c (match-beginning 0))))
      (cons (string-trim c) nil))))

(defun memory--review-card (title category keywords body relations)
  (concat "Title: " title "\nCategory: " (or category "") "\nKeywords: " keywords
          "\n\n" body "\n"
          (if relations (concat "\n" relations "\n") "")))

(defun memory--review-canon (s)
  "S as it is compared and printed: ’ for ', no trailing newlines."
  (replace-regexp-in-string "\n+\\'" "" (replace-regexp-in-string "'" "’" s t t) t t))

(defun memory--review-diff (before after)
  (let ((b (make-temp-file "memory-before-"))
        (a (make-temp-file "memory-after-")))
    (unwind-protect
        (progn
          (let ((coding-system-for-write 'utf-8))
            (with-temp-file b (insert before))
            (with-temp-file a (insert after)))
          (with-temp-buffer
            (let* ((coding-system-for-read 'utf-8)
                   (status (call-process "diff" nil t nil "-u" "--label" "current"
                                         "--label" "proposed" b a)))
              (unless (memq status '(0 1))
                (error "Cannot make the review diff (diff exit %s)" status))
              (when (= status 0) (error "Nothing would change: no review, no write"))
              (memory--review-canon (buffer-string)))))
      (delete-file b)
      (delete-file a))))

(defun memory--entry-or-error (id)
  (or (memory-get id) (error "Entry [%d] not found" id)))

(defun memory-review-update (id body category keywords title)
  "The review an `update' of ID with these arguments must carry."
  (let* ((e (memory--entry-or-error id))
         (parts (memory--split-relations (plist-get e :content)))
         (old-kw (memory--normalize-keywords (mapconcat #'identity (plist-get e :tags) ", ")))
         (new-body (if (and body (not (string-empty-p (string-trim body)))) (string-trim body) (car parts))))
    (memory--review-diff
     (memory--review-card (plist-get e :title) (plist-get e :category) old-kw (car parts) (cdr parts))
     (memory--review-card (or title (plist-get e :title)) (or category (plist-get e :category))
                          (if keywords (memory--normalize-keywords keywords) old-kw)
                          new-body (cdr parts)))))

(defun memory-review-tag (id new-kw)
  "The review a `tag' of ID with NEW-KW must carry."
  (let* ((e (memory--entry-or-error id))
         (parts (memory--split-relations (plist-get e :content)))
         (old-kw (memory--normalize-keywords (mapconcat #'identity (plist-get e :tags) ", ")))
         (card (lambda (kw) (memory--review-card (plist-get e :title) (plist-get e :category)
                                                 kw (car parts) (cdr parts)))))
    (memory--review-diff (funcall card old-kw)
                         (funcall card (memory--normalize-keywords (concat old-kw ", " (or new-kw "")))))))

(defun memory-review-check (given expected verb)
  "Refuse unless GIVEN is the review EXPECTED (both canonical)."
  (unless given
    (error "%s requires --review with the exact diff; print it with: tilth memory review %s …" verb verb))
  ;; Compared as UTF-8 bytes, because without a UTF-8 locale Emacs reads its arguments
  ;; as raw bytes, and a correct review with a ’ in it would not match.
  (unless (string= (encode-coding-string (memory--review-canon given) 'utf-8)
                   (encode-coding-string expected 'utf-8))
    (error "Review differs from the change, or the entry changed since it was made. Nothing written; print a fresh one with: tilth memory review %s …" verb)))

(defun memory-review-cli ()
  "Print the review for an update or tag. Reads, never writes."
  (let ((args command-line-args-left))
    (setq command-line-args-left nil)
    (when (string= (car args) "--") (setq args (cdr args)))
    (pcase (car args)
      ("update"
       (let ((rest (cddr args)))
         (princ (concat (memory-review-update (string-to-number (nth 1 args))
                                              (memory--arg-val rest "--body")
                                              (memory--arg-val rest "--category")
                                              (memory--arg-val rest "--keywords")
                                              (memory--arg-val rest "--title"))
                        "\n"))))
      ("tag"
       (princ (concat (memory-review-tag (string-to-number (nth 1 args)) (nth 2 args)) "\n")))
      (_ (princ "memory-review.el — update <id> --category C --keywords \"k\" [--title T] [--body 'TEXT'] | tag <id> \"kw\"\n")))))

;;; memory-review.el ends here
