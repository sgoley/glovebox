-- Clean Room hardened DuckDB session defaults.
--
-- The runtime applies this script before user, pipeline, or agent SQL executes.
-- Resource limits are conservative defaults for a portable sandbox. Clean Room
-- profile adapters may issue their own memory_limit, threads, or timeout
-- settings immediately after opening the session and before locking the
-- configuration. Once lock_configuration is enabled, those settings cannot be
-- weakened from inside the sandbox.

SET memory_limit = '1GB';
SET threads = 2;
SET enable_progress_bar = false;

-- Hermetic sandboxes must not silently reach object storage, HTTP endpoints,
-- or arbitrary host paths through DuckDB engine features.
SET enable_external_access = false;

-- Extension autoloading and autoinstallation would re-open implicit network
-- and filesystem access paths, so they are disabled alongside external access.
SET autoload_known_extensions = false;
SET autoinstall_known_extensions = false;

-- Lock after every mutable default above is in place. Clean Room overrides
-- happen before this statement; downstream SQL cannot unlock or relax them.
SET lock_configuration = true;
