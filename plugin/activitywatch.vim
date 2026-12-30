if exists("g:loaded_activitywatch")
        finish
endif
let g:loaded_activitywatch = 1

" compatibility mode which set this script to run with default vim settings
let s:save_cpo = &cpo
set cpo&vim

let s:nvim = has('nvim')

let s:last_heartbeat = localtime()
let s:file = ''
let s:language = ''
let s:project = ''
" What the last heartbeat said, or {} if none was sent since :AWStop.
let s:last_data = {}
" Set when the time until the next heartbeat must not count: the user was
" somewhere else, or nothing was recorded.
let s:was_away = 1
" Set between leaving the editor and coming back.
let s:left = 0

let s:has_git = executable('git')
let s:last_branch_update = 0
let s:is_changed_branch = 0
let s:branch_output = ''
let s:branch = ''

let s:connected = 0
" Bumped by :AWStop and on every bucket create, so replies to requests sent
" earlier cannot change the connection state.
let s:session = 0
" Set once a heartbeat 404 made us re-create the bucket, cleared when a
" heartbeat succeeds again, so a persistent 404 cannot loop.
let s:bucket_recreated = 0
" Set when a server error (5xx) has been shown, cleared when a heartbeat
" succeeds again, so a failing server reports once instead of on every beat.
let s:server_error_shown = 0
" When to try an unreachable aw-server again (localtime), or 0 if we should not.
let s:retry_at = 0
let s:retry_interval = get(g:, 'aw_retry_interval', 30)
let s:apiurl_host = get(g:, 'aw_apiurl_host', '127.0.0.1')
let s:apiurl_port = get(g:, 'aw_apiurl_port', '5600')
let s:api_timeout = get(g:, 'aw_api_timeout', 2)
if type(s:api_timeout) == type(0.0)
    " Job argv items must be strings or numbers; a Float raises E806.
    let s:api_timeout = string(s:api_timeout)
endif
" An aw-server on this computer is never behind a proxy, but curl would ask the
" one in $http_proxy for it.
let s:proxy_args = s:apiurl_host =~? '^\(localhost\|127\.[0-9.]\+\|\[::1\]\)$'
    \ ? ['--noproxy', '*'] : []
let s:base_apiurl = printf('http://%s:%s/api/0', s:apiurl_host, s:apiurl_port)
" Percent-encode everything in a bucket id that is not RFC 3986 "unreserved".
" Non-ASCII characters are left as-is: they are valid UTF-8 path data, and
" char2nr() would give their codepoint rather than their encoded bytes.
function! s:UrlEscapeChar(char) abort
    return char2nr(a:char) > 127 ? a:char : printf('%%%02X', char2nr(a:char))
endfunc

function! s:UrlEncode(str) abort
    return substitute(a:str, '[^A-Za-z0-9._~-]', '\=s:UrlEscapeChar(submatch(0))', 'g')
endfunc

let s:hostname = get(g:, 'aw_hostname', hostname())
let s:bucketname = printf('aw-watcher-vim_%s', s:hostname)
" Bucket ids are URL path segments, so any character curl would treat as
" structure (space, /, ?, #, %) has to be percent-encoded in the URL. The id
" itself stays raw in the create payload and in the stored data.
let s:bucket_urlname = s:UrlEncode(s:bucketname)
let s:bucket_apiurl = printf('%s/buckets/%s', s:base_apiurl, s:bucket_urlname)
let s:heartbeat_apiurl = printf('%s/heartbeat?pulsetime=', s:bucket_apiurl)
" Seconds without a key that still count as using the editor, e.g. reading.
" Three minutes is also when aw-watcher-afk calls the user away.
let s:pulsetime = get(g:, 'aw_pulsetime', 180)
if type(s:pulsetime) == type(0.0)
    let s:pulsetime = string(s:pulsetime)
endif

" Pending requests keyed by job/channel id.
let s:http_requests = {}
" Heartbeats waiting for the one before them. aw-server needs them in order: one
" that overtakes another makes it lose the time in between.
let s:heartbeat_queue = []

" json_encode() raises E474 on a string holding bytes that are not valid UTF-8
" (Neovim; Vim substitutes U+FFFD). Without a guard the failing `let` leaves an
" empty `-d ''` in the list and curl posts an empty body, which the server
" rejects with 400 and the heartbeat is lost silently. Run strtrans() on only the
" strings that cannot be encoded, so the heartbeat is recorded with the
" offending bytes visible (e.g. "caf<e9>.txt") rather than dropped. Strings that
" do encode are sent unchanged: a bad file name must not alter "project".
function! s:JsonSafeString(str) abort
    try
        call json_encode(a:str)
        return a:str
    catch /E474/
        return strtrans(a:str)
    endtry
endfunc

function! s:JsonSafeDeep(value) abort
    let l:type = type(a:value)
    if l:type == type('')
        return s:JsonSafeString(a:value)
    elseif l:type == type([])
        return map(copy(a:value), {_, v -> s:JsonSafeDeep(v)})
    elseif l:type == type({})
        let l:out = {}
        for [l:key, l:val] in items(a:value)
            let l:out[s:JsonSafeDeep(l:key)] = s:JsonSafeDeep(l:val)
        endfor
        return l:out
    endif
    return a:value
endfunc

function! s:JsonEncode(data) abort
    try
        return json_encode(a:data)
    catch /E474/
        return json_encode(s:JsonSafeDeep(a:data))
    endtry
endfunc

" The key goes to curl through stdin: as an argument, every user of this computer
" could read it in the process list.
function! s:CurlAuthConfig() abort
    let l:key = substitute(get(g:, 'aw_api_key', ''), '^[ \t\r\n]*\|[ \t\r\n]*$', '', 'g')
    return l:key ==# '' ? ''
        \ : printf("header = \"Authorization: Bearer %s\"\n", escape(l:key, '\"'))
endfunc

function! HTTPPostJson(url, data) abort
    let l:auth = s:CurlAuthConfig()
    let l:req = ['curl', '-sS', a:url,
        \ '-H', 'Content-Type: application/json',
        \ '-X', 'POST',
        \ '-d', s:JsonEncode(a:data),
        \ '-o', '/dev/null',
        \ '-m', s:api_timeout,
        \ '-w', "%{http_code}"] + s:proxy_args + (l:auth ==# '' ? [] : ['-K', '-'])
    if s:nvim
        let l:req_job = jobstart(l:req,
            \ {"detach": 1,
            \  "on_stdout": "HTTPPostOnStdoutNeovim",
            \  "on_stderr": "HTTPPostOnStderrNeovim",
            \  "on_exit": "HTTPPostOnExitNeovim",
        \ })
        if l:auth !=# ''
            call chansend(l:req_job, l:auth)
            call chanclose(l:req_job, 'stdin')
        endif
        let l:jobid_str = printf('%d', l:req_job)
    else
        let l:req_job = job_start(l:req,
            \ {"out_cb": "HTTPPostOnStdoutVim",
            \  "err_cb": "HTTPPostOnStderrVim",
            \  "close_cb": "HTTPPostOnExitVim",
            \  "in_mode": "raw",
        \ })
        if l:auth !=# ''
            call ch_sendraw(l:req_job, l:auth)
            call ch_close_in(l:req_job)
        endif
        let l:jobid_str = printf('%d', ch_info(job_getchannel(l:req_job)).id)
    endif
    let s:http_requests[l:jobid_str] = {'url': a:url, 'status': '', 'error': '', 'session': s:session}
endfunc

" Send the next waiting heartbeat, unless a request is still on its way.
function! s:SendNextHeartbeat()
    for l:request in values(s:http_requests)
        if l:request.session == s:session
            return
        endif
    endfor
    while !empty(s:heartbeat_queue)
        let l:next = remove(s:heartbeat_queue, 0)
        " Drop what was queued before :AWStop, a bucket create or a lost server
        if s:connected && l:next.session == s:session
            call HTTPPostJson(s:heartbeat_apiurl . l:next.pulsetime, l:next.body)
            return
        endif
    endwhile
endfunc

function! s:QueueHeartbeat(timestamp, data, pulsetime)
    call add(s:heartbeat_queue, {'session': s:session, 'pulsetime': a:pulsetime, 'body':
        \ {'duration': 0, 'timestamp': a:timestamp, 'data': a:data}})
    call s:SendNextHeartbeat()
endfunc

function! HTTPPostOnExitNeovim(jobid, exitcode, eventtype)
    let l:jobid_str = printf('%d', a:jobid)
    let l:status_code = str2nr(s:http_requests[l:jobid_str].status)
    call HTTPPostOnExit(l:jobid_str, l:status_code)
    call s:SendNextHeartbeat()
endfunc

function! HTTPPostOnExitVim(jobmsg)
    " cut out channelnum from string 'channel X running'
    let l:jobid_str = substitute(a:jobmsg, '[ A-Za-z]*', '', "g")
    let l:status_code = str2nr(s:http_requests[l:jobid_str].status)
    call HTTPPostOnExit(l:jobid_str, l:status_code)
    call s:SendNextHeartbeat()
endfunc

function! HTTPPostOnExit(jobid_str, status_code)
    let l:request = remove(s:http_requests, a:jobid_str)
    if l:request.session != s:session
        " Sent before :AWStop or a bucket (re-)create; it must not undo them
        return
    endif
    let l:heartbeat = stridx(l:request.url, s:heartbeat_apiurl) == 0
    if a:status_code == 0
        " We cannot connect to aw-server. It may still be starting, or restart
        " later: keep trying while the editor is used, but say so only once.
        let l:first_failure = s:retry_at == 0
        let s:connected = 0
        let s:retry_at = localtime() + s:retry_interval
        if !l:first_failure
            return
        endif
        echoerr printf("aw-watcher-vim: Failed to connect to aw-server at %s. %s Logging is paused and resumes when aw-server answers. Use ':AWStart' to retry now", l:request.url, substitute(l:request.error, '^\_s*\|\_s*$', '', 'g'))
    elseif a:status_code >= 100 && a:status_code < 300 || a:status_code == 304
        " We are connected!
        let s:connected = 1
        let s:retry_at = 0
        if l:heartbeat
            let s:bucket_recreated = 0
            let s:server_error_shown = 0
        else
            " Say what is open now, or reading it until the first key is lost
            call s:Heartbeat()
        endif
    elseif a:status_code == 404 && l:heartbeat && !s:bucket_recreated
        " The bucket is gone (deleted in the web UI, or aw-server restarted
        " onto a fresh database): re-create it once, pausing heartbeats until
        " the create succeeds.
        let s:connected = 0
        let s:bucket_recreated = 1
        call s:CreateBucket()
    elseif a:status_code >= 500 && !l:heartbeat
        " The bucket create failed, e.g. aw-server is still starting: nothing
        " is connected, so retry like an unreachable server, saying so once.
        let l:first_failure = s:retry_at == 0
        let s:connected = 0
        let s:retry_at = localtime() + s:retry_interval
        if !l:first_failure
            return
        endif
        echoerr printf("aw-watcher-vim: aw-server answered with status code %d. Logging is paused and resumes when aw-server answers. Use ':AWStart' to retry now", a:status_code)
    elseif a:status_code >= 500
        " A server error can pass (a restart, a full disk): keep sending
        " heartbeats, and say so once until one succeeds again.
        if l:request.url ==# s:heartbeat_apiurl . '0'
            " The next one has to keep the time away out instead
            if empty(s:heartbeat_queue)
                let s:was_away = 1
            else
                let s:heartbeat_queue[0].pulsetime = 0
            endif
        endif
        if !s:server_error_shown
            let s:server_error_shown = 1
            echoerr printf("aw-watcher-vim: aw-server answered with status code %d. Heartbeats continue; see aw-server logs for the reason.", a:status_code)
        endif
    else
        " aw-server didn't like our request
        let s:connected = 0
        let s:retry_at = 0
        let s:session += 1
        if a:status_code == 401
            echoerr printf("aw-watcher-vim: aw-server %s. Nothing is logged. Set g:aw_api_key to the api_key in aw-server's config file, then use ':AWStart'", s:CurlAuthConfig() ==# '' ? 'asks for an API key' : 'does not accept the API key in g:aw_api_key')
            return
        endif
        echoerr printf("aw-watcher-vim: aw-server did not accept our request with status code %d. Logging will be disabled. See aw-server logs for the reason. You can retry with ':AWStart'", a:status_code)
    endif
endfunc

function! HTTPPostOnStdoutVim(jobmsg, data)
    " cut out channelnum from string 'channel X running'
    let l:jobid_str = substitute(a:jobmsg, '[ A-Za-z]*', '', "g")
    let s:http_requests[l:jobid_str].status .= a:data
    "echo printf('aw-watcher-vim job %d stdout: %s', l:jobid_str, json_encode(a:data))
endfunc

function! HTTPPostOnStdoutNeovim(jobid, data, event)
    if a:data != ['']
        let l:jobid_str = printf('%d', a:jobid)
        let s:http_requests[l:jobid_str].status .= join(a:data, "\n")
        "echo printf('aw-watcher-vim job %d stdout: %s', a:jobid, json_encode(a:data))
    endif
endfunc

function! HTTPPostOnStderrVim(jobmsg, data)
    let l:jobid_str = substitute(a:jobmsg, '[ A-Za-z]*', '', "g")
    let s:http_requests[l:jobid_str].error .= a:data . "\n"
endfunc

function! HTTPPostOnStderrNeovim(jobid, data, event)
    let l:jobid_str = printf('%d', a:jobid)
    let s:http_requests[l:jobid_str].error .= join(a:data, "\n")
endfunc

function! s:CreateBucket()
    let s:session += 1
    " What happened before this connection is not known
    let s:was_away = 1
    let l:body = {
        \ 'name': s:bucketname,
        \ 'hostname': s:hostname,
        \ 'client': 'aw-watcher-vim',
        \ 'type': 'app.editor.activity'
    \}
    call HTTPPostJson(s:bucket_apiurl, l:body)
endfunc

" git is asked in the background, so that the editor never waits for it. No
" output means no branch: not a repository, a detached HEAD or a git before 2.22.
function! s:GitBranchOnStdoutVim(channel, line) abort
    let s:branch_output = a:line
endfunc

function! s:GitBranchOnStdoutNeovim(jobid, data, event) abort
    if a:data != ['']
        let s:branch_output = a:data[0]
    endif
endfunc

function! s:GitBranchDone(...) abort
    if s:branch_output != s:branch
        let s:branch = s:branch_output
        let s:is_changed_branch = 1
        " Tell aw-server now, or the time until the next key has no branch
        call s:Heartbeat()
    endif
endfunc

function! s:RefreshGitBranch(localtime) abort
    if !s:has_git || a:localtime - s:last_branch_update <= 5
        return
    endif
    let s:last_branch_update = a:localtime
    let s:branch_output = ''
    let l:cmd = ['git', 'branch', '--show-current']
    if s:nvim
        call jobstart(l:cmd,
            \ {"on_stdout": function("s:GitBranchOnStdoutNeovim"),
            \  "on_exit": function("s:GitBranchDone"),
        \ })
    else
        call job_start(l:cmd,
            \ {"out_cb": function("s:GitBranchOnStdoutVim"),
            \  "close_cb": function("s:GitBranchDone"),
            \  "err_io": "null",
        \ })
    endif
endfunc

function! s:Heartbeat()
    " Only send heartbeats if we can connect to aw-server
    if s:connected < 1
        if s:retry_at > 0 && localtime() >= s:retry_at
            let s:retry_at = localtime() + s:retry_interval
            call s:CreateBucket()
        endif
        return
    endif
    let l:duration = 0
    let l:localtime = localtime()
    let l:timestamp = strftime('%FT%H:%M:%S%z')
    let l:file = expand('%:p')
    let l:language = &filetype
    let l:project = getcwd()
    if s:project != l:project
        " The branch of another project says nothing about this one
        let s:branch = ''
        let s:last_branch_update = 0
    endif
    call s:RefreshGitBranch(l:localtime)
    " Only send heartbeat if data was changed or more than 1 second has passed
    " since last heartbeat
    if    s:file != l:file ||
        \ s:language != l:language ||
        \ s:project != l:project ||
        \ s:is_changed_branch == 1 ||
        \ s:was_away ||
        \ l:localtime - s:last_heartbeat > 1

        let l:data = {
            \ 'file': l:file,
            \ 'language': l:language,
            \ 'project': l:project
        \}
        if s:branch != ''
            let l:data['branch'] = s:branch
        endif
        " The time since the last heartbeat belongs to the file being left
        if !s:was_away && !empty(s:last_data) && s:last_data != l:data && l:localtime - s:last_heartbeat > 1
            call s:QueueHeartbeat(l:timestamp, s:last_data, s:pulsetime)
        endif
        " A pulsetime of 0 starts a new event instead of filling the time away
        call s:QueueHeartbeat(l:timestamp, l:data, s:was_away ? 0 : s:pulsetime)
        let s:was_away = 0
        let s:last_data = l:data
        let s:file = l:file
        let s:language = l:language
        let s:project = l:project
        let s:last_heartbeat = l:localtime
        let s:is_changed_branch = 0
    endif
endfunc

" The user goes to another window or suspends the editor. Not every terminal
" tells; without it, up to s:pulsetime spent elsewhere counts for the editor.
function! s:Leave()
    if s:connected && !s:was_away && !empty(s:last_data)
        call s:QueueHeartbeat(strftime('%FT%H:%M:%S%z'), s:last_data, s:pulsetime)
    endif
    let s:was_away = 1
    let s:left = 1
endfunc

function! s:Return()
    if s:left
        " Again, in case something sent a heartbeat meanwhile
        let s:was_away = 1
        let s:left = 0
    endif
    call s:Heartbeat()
endfunc

function! AWStart()
    let s:bucket_recreated = 0
    let s:server_error_shown = 0
    let s:retry_at = 0
    call s:CreateBucket()
    call s:RefreshGitBranch(localtime())
endfunc

function! AWStop()
    let s:session += 1
    let s:connected = 0
    let s:retry_at = 0
    let s:last_data = {}
endfunc

augroup ActivityWatch
    autocmd VimEnter * call AWStart()
    autocmd BufEnter,CursorMoved,CursorMovedI * call s:Heartbeat()
    autocmd CmdlineEnter,CmdlineChanged * call s:Heartbeat()
    autocmd FocusLost * call s:Leave()
    autocmd FocusGained * call s:Return()
    if exists('##VimSuspend')
        autocmd VimSuspend * call s:Leave()
        autocmd VimResume * call s:Return()
    endif
augroup END

command! AWHeartbeat call s:Heartbeat()
command! AWStart call AWStart()
command! AWStop call AWStop()
command! AWStatus echom printf('aw-watcher-vim running: %b', s:connected)

" reset compatibility mode
let &cpo = s:save_cpo
