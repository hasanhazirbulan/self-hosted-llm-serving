# Redis time gives all gateway replicas the same rate and quota boundaries.
RATE_LIMIT = """
local now = tonumber(redis.call('TIME')[1])
local minute = math.floor(now / 60)
local reset = 60 - now % 60
local key = KEYS[1] .. ':' .. minute
if tonumber(redis.call('GET', key) or '0') >= tonumber(ARGV[1]) then
  return reset
end
if redis.call('INCR', key) == 1 then
  redis.call('EXPIRE', key, reset)
end
return 0
"""

RESERVE = """
local now = tonumber(redis.call('TIME')[1])
local day = math.floor(now / 86400)
local reset = 86400 - now % 86400
local key = KEYS[1] .. ':' .. day
local requested = tonumber(ARGV[1])
local used = tonumber(redis.call('GET', key) or '0')
if used + requested > tonumber(ARGV[2]) then
  return {'', reset}
end
redis.call('INCRBY', key, requested)
-- Keep yesterday's counter available to settle requests spanning UTC midnight.
redis.call('EXPIREAT', key, (day + 2) * 86400)
return {key, 0}
"""

REFUND = """
if redis.call('EXISTS', KEYS[1]) == 1 then
  redis.call('DECRBY', KEYS[1], ARGV[1])
end
"""
