#pragma once

#include "MTLScanout.h"
#include "Emu/RSX/Utils/rsx_utils.h"

namespace mtl::memory
{
	constexpr u32 local = ~0u;
	constexpr u32 page_size = 1u << 20;
	constexpr u32 page_mask = page_size - 1;

	constexpr bool valid_range(u32 address, u64 end, u32 io, u32 local_size)
	{
		constexpr u32 base = rsx::constants::local_mem_base;
		if (end <= address) return false;
		if (io == local)
			return address >= base && local_size <= scanout::max_local_bytes && end <= u64{base} + local_size;
		return address && end <= base && !((io ^ address) & page_mask) && u64{io} + (end - address) <= (1ull << 32);
	}

	template <typename Table, typename Tiles>
	u32 map_main(u32 offset, u64 bytes, u32 main_size, const Table& table, const Tiles& tiles)
	{
		if (!bytes || bytes > scanout::max_snapshot_bytes || offset >= main_size || bytes > main_size - offset) return 0;
		for (const auto& tile : tiles)
		{
			if (tile.bound && tile.location == CELL_GCM_LOCATION_MAIN &&
				offset < u64{tile.offset} + tile.size && tile.offset < offset + bytes) return 0;
		}
		const u32 address = table.get_addr(offset);
		if (!valid_range(address, address + bytes, offset, 0)) return 0;
		for (u64 page = offset & ~page_mask; page < offset + bytes; page += page_size)
		{
			const u32 effective = (address & ~page_mask) + static_cast<u32>(page - (offset & ~page_mask));
			if (table.get_addr(static_cast<u32>(page)) != effective || table.io[effective >> 20] != page) return 0;
		}
		return address;
	}
}
