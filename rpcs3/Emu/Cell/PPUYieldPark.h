#pragma once

#include <cstdint>

class ppu_yield_park
{
	std::uint64_t m_start_us = 0;
	std::uint64_t m_lr = 0;
	std::uint64_t m_next_index = 0;
	std::uint32_t m_cia = 0;
	std::uint32_t m_count = 0;

public:
	bool should_park(std::uint32_t cia, std::uint64_t lr, std::uint64_t syscall_index, std::uint64_t now_us)
	{
		if (!m_count || cia != m_cia || lr != m_lr || syscall_index != m_next_index || now_us - m_start_us > 100)
		{
			m_start_us = now_us;
			m_cia = cia;
			m_lr = lr;
			m_count = 0;
		}

		m_next_index = syscall_index + 1;
		if (++m_count < 16)
		{
			return false;
		}

		m_count = 0;
		return true;
	}
};
