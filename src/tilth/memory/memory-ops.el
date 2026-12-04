;;; memory-ops.el --- reads the memory file -*- lexical-binding: t -*-

;; Read-only operations over memory.org.
;;
;; Invocation from shell:
;;   emacs --batch --load memory-ops.el --eval "(memory-cli)" -- get 42
;;   emacs --batch --load memory-ops.el --eval "(memory-cli)" -- query "term"
;;   emacs --batch --load memory-ops.el --eval "(memory-cli)" -- list
;;   emacs --batch --load memory-ops.el --eval "(memory-cli)" -- list --category theory
;;   emacs --batch --load memory-ops.el --eval "(memory-cli)" -- snapshot
;;   emacs --batch --load memory-ops.el --eval "(memory-cli)" -- search-keywords kw1 kw2 ...

(require 'org)

(defun tilth-conf (key)
  "KEY from this install's tilth.toml, via tilth.config in the interpreter that
has tilth installed: $TILTH_PYTHON, which `tilth memory` sets, else python3 with
this file's own package on PYTHONPATH. A failure is an error, never a path."
  (let* ((here (file-name-directory (or load-file-name buffer-file-name default-directory)))
         (src (expand-file-name "../.." here))
         (process-environment
          (cons (concat "PYTHONPATH=" src (if (getenv "PYTHONPATH") (concat path-separator (getenv "PYTHONPATH")) ""))
                process-environment)))
    (with-temp-buffer
      ;; path-separator and the python fallback are for native Windows Emacs,
      ;; where PATH entries split on ";" and python3 is often absent.
      (let ((status (call-process (or (getenv "TILTH_PYTHON") (executable-find "python3")
                                      (executable-find "python") "python3")
                                  nil t nil
                                  "-P" "-m" "tilth.config" "get" key)))
        (unless (eq status 0)
          (error "tilth-conf %s failed (%s): %s" key status (string-trim (buffer-string))))
        (string-trim (buffer-string))))))

(defvar memory-org-file
  (let ((file (tilth-conf "paths.memory_org")))
    (when (string-empty-p file)
      (error "There is no memory file: paths.memory_org is empty in tilth.toml"))
    (expand-file-name file))
  "Path to the memory.org export. Generated fresh at session start.")


;;; --- Parsing helpers ---

(defun memory--parse-id (heading)
  "Extract integer ID from heading '[42] Title', or return nil."
  (when (string-match "^\\[\\([0-9]+\\)\\]" heading)
    (string-to-number (match-string 1 heading))))

(defun memory--parse-title (heading)
  "Extract bare title from '[42] Title', stripping the ID prefix."
  (string-trim
   (if (string-match "^\\[[0-9]+\\] \\(.*\\)" heading)
       (match-string 1 heading)
     heading)))

(defun memory--parse-tags ()
  "Return tags list for the current entry, from the :KEYWORDS: property (comma-separated).
Must be called while point is inside an org entry. :TAGS: is reserved by org internals."
  (let ((tags-str (org-entry-get nil "KEYWORDS")))
    (if (and tags-str (not (string-empty-p (string-trim tags-str))))
        (mapcar #'string-trim (split-string tags-str "," t))
      '())))

(defun memory--entry-body ()
  "Return body text of current entry, skipping the properties drawer.
Positions point past :PROPERTIES:...:END: before grabbing content."
  (save-excursion
    (org-end-of-meta-data t)   ; skip drawer; t = also skip blank lines after
    (let ((start (point))
          (end (save-excursion
                 (outline-next-heading)
                 (point))))
      (string-trim (buffer-substring-no-properties start end)))))


;;; --- Core map ---

(defun memory--map-entries (fn)
  "Call FN at each top-level entry in memory.org. Return list of non-nil results.
Uses find-file-noselect so org-map-entries 'file scope works correctly."
  (unless (file-exists-p memory-org-file)
    (error "memory.org not found at %s — run export-memory.py first" memory-org-file))
  (let ((buf (find-file-noselect memory-org-file)))
    (with-current-buffer buf
      (org-mode)
      (let (results)
        (org-map-entries
         (lambda ()
           (when (= 1 (org-outline-level))
             (let ((result (funcall fn)))
               (when result (push result results)))))
         nil 'file)
        (nreverse results)))))


;;; --- Relation parser ---

(defun memory--parse-relations (body)
  "Parse Relations section from BODY text. Returns list of (id . type) cons cells.
Matches lines of the form: - [N] Title (type...) under a Relations: heading."
  (let (rels in-relations)
    (dolist (line (split-string body "\n"))
      (cond
       ((string-match-p "^[[:space:]]*Relations:[[:space:]]*$" line)
        (setq in-relations t))
       ((and in-relations
             (string-match "^[[:space:]]*-[[:space:]]*\\[\\([0-9]+\\)\\][^(]*(\\([a-zA-Z_]+\\)" line))
        (push (cons (string-to-number (match-string 1 line))
                    (match-string 2 line))
              rels))
       ((and in-relations
             (not (string-match-p "^[[:space:]]*-" line))
             (not (string-empty-p (string-trim line))))
        (setq in-relations nil))))
    (nreverse rels)))


;;; --- Public API ---

(defun memory-get (id)
  "Return plist for entry ID, or nil if not found.
Plist keys: :id :title :category :tags :content"
  (car (memory--map-entries
        (lambda ()
          (let* ((heading  (org-get-heading))
                 (entry-id (memory--parse-id heading)))
            (when (and entry-id (= entry-id id))
              (list :id       entry-id
                    :title    (memory--parse-title heading)
                    :category (org-entry-get nil "CATEGORY")
                    :tags     (memory--parse-tags)
                    :content  (memory--entry-body))))))))

(defun memory-list (&optional category)
  "Return list of summary plists for all entries, optionally filtered by CATEGORY.
Each plist has :id :title :category."
  (memory--map-entries
   (lambda ()
     (let* ((heading  (org-get-heading))
            (entry-id (memory--parse-id heading))
            (cat      (org-entry-get nil "CATEGORY")))
       (when (and entry-id
                  (or (null category)
                      (string= cat category)))
         (list :id       entry-id
               :title    (memory--parse-title heading)
               :category cat))))))

(defun memory-query (term)
  "Return summary plists for entries where TERM appears in title, tags, or body.
Case-insensitive."
  (let ((pattern (regexp-quote (downcase term))))
    (memory--map-entries
     (lambda ()
       (let* ((heading  (org-get-heading))
              (entry-id (memory--parse-id heading))
              (cat      (org-entry-get nil "CATEGORY"))
              (tags     (mapconcat #'identity (memory--parse-tags) " "))
              (body     (memory--entry-body)))
         (when (and entry-id
                    (or (string-match-p pattern (downcase heading))
                        (string-match-p pattern (downcase tags))
                        (string-match-p pattern (downcase body))))
           (list :id       entry-id
                 :title    (memory--parse-title heading)
                 :category cat)))))))


(defun memory-snapshot ()
  "Return list of serialized lines for all entries; format matches llm.py serialize().
Each line: [id] title [tag1, tag2] | →[tid] type; →[tid2] type2"
  (memory--map-entries
   (lambda ()
     (let* ((heading (org-get-heading))
            (id      (memory--parse-id heading))
            (title   (memory--parse-title heading))
            (tags    (memory--parse-tags))
            (body    (memory--entry-body))
            (rels    (memory--parse-relations body)))
       (when id
         (let ((line (format "[%d] %s" id title)))
           (when tags
             (setq line (concat line " [" (mapconcat #'identity tags ", ") "]")))
           (when rels
             (setq line (concat line " | "
                                (mapconcat (lambda (r)
                                             (format "→[%d] %s" (car r) (cdr r)))
                                           rels "; "))))
           line))))))

(defun memory--load-all-lightweight ()
  "Return list of plists (:id :heading :tags-str :body) with all text lowercased.
One file scan — used by search-keywords to avoid repeated traversals."
  (memory--map-entries
   (lambda ()
     (let* ((heading (org-get-heading))
            (id      (memory--parse-id heading))
            (tags    (mapconcat #'identity (memory--parse-tags) " "))
            (body    (memory--entry-body)))
       (when id
         (list :id id
               :heading (downcase heading)
               :tags-str (downcase tags)
               :body (downcase body)))))))

(defun memory-search-keywords (keywords &optional max-results)
  "Search entries matching any keyword in KEYWORDS (list of strings).
Scans the file once, then matches each keyword in order until MAX-RESULTS (default 2) found.
Returns list of '[id] matched: keyword' strings."
  (let ((max   (or max-results 2))
        (all   (memory--load-all-lightweight))
        seen results)
    (catch 'done
      (dolist (kw keywords)
        (let ((pat (regexp-quote (downcase kw))))
          (dolist (entry all)
            (let ((id (plist-get entry :id)))
              (when (and (not (member id seen))
                         (or (string-match-p pat (plist-get entry :heading))
                             (string-match-p pat (plist-get entry :tags-str))
                             (string-match-p pat (plist-get entry :body))))
                (push id seen)
                (push (format "[%d] matched: %s" id kw) results)
                (when (>= (length results) max)
                  (throw 'done nil))))))))
    (nreverse results)))


;;; --- Output formatters ---

(defun memory--print-summary (entry)
  "Print one-line summary of ENTRY to stdout."
  (princ (format "[%d]  %-12s  %s\n"
                 (plist-get entry :id)
                 (or (plist-get entry :category) "")
                 (plist-get entry :title))))

(defun memory--print-full (entry)
  "Print full entry content to stdout."
  (princ (format "[%d] %s\nCategory: %s\nTags: %s\n\n%s\n"
                 (plist-get entry :id)
                 (plist-get entry :title)
                 (or (plist-get entry :category) "")
                 (mapconcat #'identity (or (plist-get entry :tags) '()) ", ")
                 (or (plist-get entry :content) ""))))


;;; --- CLI dispatch ---

(defun memory-cli ()
  "Dispatch CLI commands from args passed after -- on the command line.
Consume command-line-args-left to prevent Emacs from processing them."
  (let ((args command-line-args-left))
    (setq command-line-args-left nil)
    (when (string= (car args) "--") (setq args (cdr args)))
    (pcase (car args)

      ("get"
       (let ((id (string-to-number (or (cadr args) "0"))))
         (if (= id 0)
             (princ "usage: get <id>\n")
           (let ((entry (memory-get id)))
             (if entry
                 (memory--print-full entry)
               (princ (format "Entry %d not found.\n" id)))))))

      ("list"
       (let* ((rest (cdr args))
              (category (when (string= (car rest) "--category") (cadr rest)))
              (entries (memory-list category)))
         (dolist (e entries)
           (memory--print-summary e))
         (princ (format "\n%d entries\n" (length entries)))))

      ("query"
       (let* ((term (cadr args))
              (entries (if term (memory-query term) '())))
         (if (null term)
             (princ "usage: query <term>\n")
           (dolist (e entries)
             (memory--print-summary e))
           (princ (format "\n%d matches\n" (length entries))))))

      ("snapshot"
       (dolist (line (memory-snapshot))
         (princ (concat line "\n"))))

      ("search-keywords"
       (let* ((keywords (cdr args))
              (results  (if keywords (memory-search-keywords keywords) '())))
         (if (null keywords)
             (princ "usage: search-keywords kw1 kw2 ...\n")
           (dolist (r results)
             (princ (concat r "\n"))))))

      (_
       (princ "memory-ops.el: read the memory shelf\n")
       (princ "Commands: get <id> | list [--category <cat>] | query <term> | snapshot | search-keywords kw1 kw2 ...\n")))))
